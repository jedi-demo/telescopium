from constellation.core.configuration import Configuration
from constellation.core.monitoring import schedule_metric
from constellation.core.transmitter_satellite import TransmitterSatellite
from constellation.core.message.cdtp2 import DataRecord
from constellation.core.commandmanager import cscp_requestable
from constellation.core.protocol.cscp1 import SatelliteState, states_except
from constellation.core.satellite import Satellite

import time
import threading
import yaml
import os
from typing import Any, Type
import ctypes

from tjmonopix2.scans.scans_calibration import CalibrationScan
from tjmonopix2.scans.scan_analog import AnalogScan
from tjmonopix2.scans.scan_threshold import ThresholdScan
from tjmonopix2.scans.tune_global_threshold import GDACTuning
from tjmonopix2.scans.tune_local_threshold import TDACTuning
from tjmonopix2.system.scan_base import ScanBase
from tjmonopix2.scans.scan_source import SourceScan
from tjmonopix2.scans.scan_ext_trigger import ExtTriggerScan
from tjmonopix2.scans.scan_noise_occupancy import NoiseOccScan
from tjmonopix2.system.bdaq53 import BDAQ53

SCAN_TYPES: dict[str, Type[ScanBase]] = {
    'all': CalibrationScan,
    'analog': AnalogScan,
    'tune_global': GDACTuning,
    'tune_local': TDACTuning,
    'threshold': ThresholdScan,
    'source': SourceScan,
    'ext_trigger': ExtTriggerScan,
    'noise_occ': NoiseOccScan,
}

class TJMonopix2(TransmitterSatellite):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calibration_scan = None
        self.scan_mode = 'all'
        self.thread_scan = None
        self._scan_error: BaseException | None = None
        self.daq: BDAQ53 | None = None
        self.scan_configuration: dict[str, Any] = {}
        self.bench_conf: dict[str, Any] = {}

    def do_initializing(self, config: Configuration) -> str:
        try:
            self.calibration_scan.close()
        except AttributeError:
            pass
        self._close_daq()
        self._scan_error = None
        self._load_config(config)
        return 'initializing done'

    def do_launching(self) -> str:
        time.sleep(15) #If the launch is done simultaneously to the power supply, needs some time to be turned on
        self._init_daq()
        return 'launching done'

    def do_reconfigure(self, partial_config: Configuration) -> str:
        if 'scan_mode' in partial_config:
            mode = partial_config['scan_mode']
            if mode not in SCAN_TYPES:
                raise ValueError(f"Unknown scan_mode '{mode}', valid: {list(SCAN_TYPES)}")
            self.scan_mode = mode
        
        if 'start_column' in partial_config:
            self.scan_configuration['start_column'] = int(partial_config['start_column'])
        if 'stop_column' in partial_config:
            self.scan_configuration['stop_column'] = int(partial_config['stop_column'])
        if 'start_row' in partial_config:
            self.scan_configuration['start_row'] = int(partial_config['start_row'])
        if 'stop_row' in partial_config:
            self.scan_configuration['stop_row'] = int(partial_config['stop_row'])
        if 'max_triggers' in partial_config:
            self.scan_configuration['max_triggers'] = int(partial_config['max_triggers']) 
        if 'scan_timeout' in partial_config:
            self.scan_configuration['scan_timeout'] = int(partial_config['scan_timeout'])
        
        return 'reconfiguring done'

    def do_starting(self, run_identifier: str) -> str:
        self.log.info(
            f'do_starting: run "{run_identifier}", scan_mode={self.scan_mode}'
        )
        
        if self._scan_error is not None:
            raise self._scan_error

        self._close_daq()

        self.calibration_scan = SCAN_TYPES[self.scan_mode](scan_config=self.scan_configuration, bench_config=self.bench_conf)

        if hasattr(self.calibration_scan, 'stop_scan'):
            self.calibration_scan.stop_scan.clear()

        self.thread_scan = threading.Thread(target=self._run_scan_work)
        self.thread_scan.start()

        self.bor['run_identifier'] = run_identifier
        self.bor['scan_mode'] = self.scan_mode
        return 'starting done'

    def do_run(self) -> str:
        assert self.thread_scan is not None
        
        while self.thread_scan.is_alive() and not self._state_thread_evt.is_set():
            if self._scan_error is not None:
                raise self._scan_error
            self.thread_scan.join(timeout=0.5)

        if self.thread_scan.is_alive():
            return 'datataking interrupted'

        if self._scan_error is not None:
            raise self._scan_error

        self.fsm.status = 'Scan completed, awaiting stop'
        while not self._state_thread_evt.is_set():
            time.sleep(1)
        return 'datataking finished'

    def do_stopping(self) -> str:
        assert self.calibration_scan is not None
        assert self.thread_scan is not None
        if hasattr(self.calibration_scan, 'stop_scan'):
            self.calibration_scan.stop_scan.set()
        self.thread_scan.join(timeout=2.0) 
        if self.thread_scan.is_alive():
            self._abort_scan_thread()
            self.thread_scan.join(timeout=30.0) 
        if self.thread_scan.is_alive():
            raise RuntimeError('Scan thread did not stop; DAQ not reinitialized')
        self.calibration_scan = None
        self.thread_scan = None
        self._init_daq()
        return 'stopping done'

    def do_landing(self) -> str:
        self._close_daq()
        return 'landing done'

    def fail_gracefully(self) -> None:
        self.log.info('fail_gracefully: Failing gracefully')
        if self.calibration_scan is not None and hasattr(self.calibration_scan, 'stop_scan'):
            self.calibration_scan.stop_scan.set()
            self.log.info('fail_gracefully: stop_scan set')
        if self.thread_scan is not None:
            self.thread_scan.join(timeout=2.0)
            if self.thread_scan.is_alive():
                self.log.warning('fail_gracefully: Thread scan did not terminate cleanly!')
                return   
        self.calibration_scan = None
        self.thread_scan = None
        self._init_daq()
        self.log.info('fail_gracefully: Failed gracefully.')

    def _run_scan_work(self) -> None:
        try:
            assert self.calibration_scan is not None
            if self.scan_mode == 'all':
                self.calibration_scan.run_calibrations()
            else:
                with self.calibration_scan:
                    self.calibration_scan.start()
        except KeyboardInterrupt:
            self.log.warning('Scan aborted by user')
        except Exception as exc:
            self._scan_error = exc
            self.log.exception('Scan failed: %s', exc)

    def _load_config(self, config: Configuration) -> None:
        config.set_default(key='tot_calib_file', value=None)
        config.set_default(key='output_directory', value=None)
        config.set_default(key='chip_config_file', value=None)
        config.set_default(key='testbench_path', value=os.path.join(os.path.join(os.path.dirname(__file__), '..'), 'testbench.yaml'))
        config.set_default(key='scan_timeout', value=100)
        config.set_default(key='scan_mode', value='all')

        config.set_default(key='send_data', value='tcp://127.0.0.1:5500')
        config.set_default(key='create_pdf', value=True)

        self.scan_mode = config.get('scan_mode')
        if self.scan_mode not in SCAN_TYPES:
            raise ValueError(f"Unknown scan_mode '{self.scan_mode}', valid: {list(SCAN_TYPES)}")
        
        self.scan_configuration = {
            'start_column': config.get_int(key='start_column'),
            'stop_column': config.get_int(key='stop_column'),
            'start_row': config.get_int(key='start_row'),
            'stop_row': config.get_int(key='stop_row'),
            'max_triggers': config.get_int(key='max_triggers'),
            
            'scan_timeout': config.get_int(key='scan_timeout'),
            
            'min_occupancy': 1,
            
            'n_injections': 100,
            
            'gdac_value_bits': range(6, -1, -1),
            
            'VCAL_LOW': 80,
            'VCAL_HIGH': 140,
            'VCAL_LOW_start': 140,
            'VCAL_LOW_stop': 0,
            'VCAL_LOW_step': -1,
        }

        with open(config.get_path(key='testbench_path', check_exists=True), 'r') as f:
            self.bench_conf = yaml.full_load(f)
            self.bench_conf['general']['output_directory'] = config.get(key='output_directory')
            self.bench_conf['modules']['module_0']['chip_0']['chip_config_file'] = config.get('chip_config_file')
            self.bench_conf['modules']['module_0']['chip_0']['chip_sn'] = config.get('chip_sn')
            self.bench_conf['modules']['module_0']['chip_0']['send_data'] = config.get('send_data')
            self.bench_conf['analysis']['create_pdf'] = config.get('create_pdf')

    def _init_daq(self) -> None:
        if self.daq is None:
            self.daq = BDAQ53(bench_config=self.bench_conf)
            self.daq.init()

    def _close_daq(self) -> None:
        daq, self.daq = self.daq, None
        if daq:
            daq.close()

    def _get_daq(self) -> BDAQ53 | None:
        scan = self.calibration_scan
        if scan is not None:
            if not getattr(scan, 'initialized', False):
                return None
            return getattr(scan, 'daq', None)
        return self.daq
    
    def _abort_scan_thread(self) -> None:
        t = self.thread_scan
        if t is None or not t.is_alive():
            return
        self.log.warning('Aborting scan thread')
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(t.ident), ctypes.py_object(KeyboardInterrupt))
    
    _SET_ALLOWED = [SatelliteState.INIT, SatelliteState.ORBIT]

    def _set_mode(self, mode: str) -> tuple[str, Any, dict[str, Any]]:
        self.scan_mode = mode
        return f"Scan reconfigured to {mode}", None, {}

    @cscp_requestable(_SET_ALLOWED)
    def set_analog_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to analog."""
        return self._set_mode('analog')

    @cscp_requestable(_SET_ALLOWED)
    def set_calibration_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to full calibration (all)."""
        return self._set_mode('all')

    @cscp_requestable(_SET_ALLOWED)
    def set_threshold_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to threshold."""
        return self._set_mode('threshold')

    @cscp_requestable(_SET_ALLOWED)
    def set_global_tune_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to global threshold tuning."""
        return self._set_mode('tune_global')

    @cscp_requestable(_SET_ALLOWED)
    def set_local_tune_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to local threshold tuning."""
        return self._set_mode('tune_local')

    @cscp_requestable(_SET_ALLOWED)
    def set_source_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to source."""
        return self._set_mode('source')

    @cscp_requestable(_SET_ALLOWED)
    def set_ext_trigger_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to external trigger."""
        return self._set_mode('ext_trigger')

    @cscp_requestable(_SET_ALLOWED)
    def set_noise_occ_scan(self) -> tuple[str, Any, dict[str, Any]]:
        """Reconfigure scan to noise occupancy."""
        return self._set_mode('noise_occ')

    @schedule_metric("temperature_fpga", 1)
    def temperature_fpga(self) -> Any:
        if self.fsm.current_state_value not in (SatelliteState.RUN, SatelliteState.ORBIT):
            return None

        daq = self._get_daq()
        if not daq:
            return None

        try:
            temp = float(daq.get_temperature_FPGA())
            limit_fpga = 60
            if temp >= limit_fpga:
                self.log.critical(f"FPGA at {temp}°C (Limit: {limit_fpga}°C)")
                
                error_msg = RuntimeError(f"FPGA overheating: {temp}°C")
                self._scan_error = error_msg
                
                if self.calibration_scan and hasattr(self.calibration_scan, 'stop_scan'):
                    self.calibration_scan.stop_scan.set()
                
                if hasattr(self, 'failure'):
                    self.failure(error_msg)
                elif hasattr(self.fsm, 'trigger_error'):
                    self.fsm.trigger_error(error_msg)
                    
            return temp
        except Exception:
            return None

    @schedule_metric("temperature_ntc", 1)
    def temperature_ntc(self) -> Any:
        if self.fsm.current_state_value not in (SatelliteState.RUN, SatelliteState.ORBIT):
            return None

        daq = self._get_daq()
        if not daq or not getattr(daq, 'enable_NTC', False):
            return None

        port = 7
        limit_ntc = 45
        try:
            temp = float(daq.get_temperature_NTC(port))
            if temp >= limit_ntc:
                self.log.critical(f"NTC at {temp}°C (Limit: {limit_ntc}°C)")
                
                error_msg = RuntimeError(f"NTC overheating: {temp}°C")
                self._scan_error = error_msg
                
                if self.calibration_scan and hasattr(self.calibration_scan, 'stop_scan'):
                    self.calibration_scan.stop_scan.set()
                
                if hasattr(self, 'failure'):
                    self.failure(error_msg)
                elif hasattr(self.fsm, 'trigger_error'):
                    self.fsm.trigger_error(error_msg)
                    
            return temp

        except Exception:
            return None
            
    @schedule_metric("ScanType", 1)
    def scantypemetric(self):
        if self.fsm.current_state_value == SatelliteState.ORBIT: 
            return "Orbiting"
        if self.fsm.current_state_value == SatelliteState.INIT: 
            return "Initialized"
        if not self.calibration_scan or not getattr(self.calibration_scan, 'initialized', False):
            return 
        if self.fsm.current_state_value == SatelliteState.RUN and self.calibration_scan: 
            return str(self.scan_mode)
        return
