# lib/radar_controller.py

"""
Radar controller for motion detection.
Supports RCWL-0516 (GPIO-based) and RD-03D (serial-based).
"""

# =============================================================================
# RD-03D DETECTION TUNING
# =============================================================================
# The RD-03D reports distance to static objects (walls, furniture). Its Kalman
# filter causes the reported distance to oscillate in a slow wave pattern
# (e.g. 6m → 2m → 6m over ~10s). When this wave dips below max_range,
# it creates a false motion trigger.
#
# To reject these false triggers, we require:
#   1. CONSECUTIVE_READINGS_REQUIRED valid in-range readings in a row
#   2. Those readings must be STABLE (std dev <= MAX_DISTANCE_STD_DEV)
#
# A false wave sweep produces rapidly changing distances (high std dev).
# A real person produces clustered, stable distances (low std dev).
#
# HOW TO TUNE:
#   - If you get false triggers in an empty room:
#       → Increase CONSECUTIVE_READINGS_REQUIRED (try 7 or 8)
#       → Decrease MAX_DISTANCE_STD_DEV (try 0.3)
#   - If real people are not detected:
#       → Decrease CONSECUTIVE_READINGS_REQUIRED (try 3 or 4)
#       → Increase MAX_DISTANCE_STD_DEV (try 0.5 or 0.6)
#   - Detection latency = CONSECUTIVE_READINGS_REQUIRED × poll interval (100ms)
#       → Current default: 5 × 100ms = 500ms added latency
#
# HOW TO DEBUG:
#   cd ~/current_state/tests
#   uv run 04_test_radar_diagnostics.py           # raw data view
#   uv run 04_test_radar_diagnostics.py --filter   # filter comparison
#
# WHAT TO OBSERVE:
#   - Raw mode: check if empty room produces in-range (✓) readings
#   - Filter mode: OLD should false-trigger, STABLE should not
#   - Walk in front: STABLE should trigger within ~0.5s
# =============================================================================
RD03D_CONSECUTIVE_READINGS_REQUIRED = 5     # readings in a row before trigger
RD03D_MAX_DISTANCE_STD_DEV = 0.4            # max allowed std dev (meters)

import sys
import time
import math
from collections import deque
from loguru import logger
from lib.settings import load_settings

try:
    import RPi.GPIO as GPIO
    IS_PI = True
except (RuntimeError, ModuleNotFoundError):
    IS_PI = False

# Try to import RD-03D library
try:
    from RdLib.Rd import Rd
    from RdLib.config import config as rd_config
    import numpy as np
    RD03D_AVAILABLE = True
except ImportError:
    RD03D_AVAILABLE = False

# Load settings
settings = load_settings()

# Valid radar models
VALID_MODELS = ["RCWL-0516", "RD-03D"]


class RadarController:
    def __init__(self):
        self.radar_model = settings["inputPins"]["radarModel"]
        self.radar_pin = settings["inputPins"]["radarPin"]
        self.enable_pin = settings["inputPins"]["radarEnablePin"]
        self.enabled = False
        
        # RCWL-0516 state
        self._last_gpio_state = None
        self._motion_active = False  # Tracks current motion state for LED
        
        # RD-03D state
        self._rd = None
        self._max_range = settings["hwFeatures"].get("radarMaxRangeMeters", 2.5)
        self._timeout = settings["hwFeatures"].get("radarTargetTimeoutSec", 1.0)
        self._last_valid_time = 0
        self._last_distance = 0
        self._target_present = False
        self._consecutive_valid = 0
        self._recent_dists = deque(maxlen=RD03D_CONSECUTIVE_READINGS_REQUIRED)
        
        # Validate radar model
        if self.radar_model not in VALID_MODELS:
            logger.error(
                f"Invalid radarModel: '{self.radar_model}'. "
                f"Valid options are: {VALID_MODELS}. "
                f"Please update settings.json and restart."
            )
            sys.exit(1)
        
        if not IS_PI:
            logger.warning("Not running on Pi. Radar detection disabled.")
            self.enabled = False
            return
        
        # Always setup enable pin so we can read switch state
        self._setup_enable_pin()
        
        # Model-specific setup
        if self.radar_model == "RCWL-0516":
            self._setup_rcwl0516()
        elif self.radar_model == "RD-03D":
            self._setup_rd03d()
    
    def _setup_enable_pin(self):
        """Setup GPIO for enable switch (always needed to check switch state)."""
        GPIO.setup(self.enable_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    
    def _setup_rcwl0516(self):
        """Setup GPIO pin for RCWL-0516 radar sensor."""
        GPIO.setup(self.radar_pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
        self._last_gpio_state = GPIO.input(self.radar_pin)
        self.enabled = True
        logger.info(f"RadarController initialized: {self.radar_model} on GPIO{self.radar_pin}")
    
    def _setup_rd03d(self):
        """Setup serial connection for RD-03D radar sensor."""
        if not RD03D_AVAILABLE:
            logger.error(
                "RD-03D requires RdLib library. "
                "Install with: pip install RdLib --break-system-packages"
            )
            self.enabled = False
            return
        
        try:
            # Initialize RD-03D
            self._rd = Rd()
            
            # Configure Kalman filter (tuned for human movement)
            rd_config.set(Kalman=True)
            rd_config.set(distance_units="m")
            rd_config.set(Kalman_Q=np.diag([0.05, 0.05, 0.05, 0.05]))
            rd_config.set(Kalman_R=np.diag([50, 50]))
            
            self.enabled = True
            logger.info(
                f"RadarController initialized: {self.radar_model} "
                f"(range: {self._max_range}m, timeout: {self._timeout}s)"
            )
        except Exception as e:
            logger.error(f"Failed to initialize RD-03D: {e}")
            self.enabled = False
    
    def is_switch_enabled(self) -> bool:
        """
        Check if radar enable switch is ON.
        Switch connects to GND when ON, so LOW = enabled.
        """
        if not IS_PI:
            return False
        return GPIO.input(self.enable_pin) == GPIO.LOW
    
    def check_motion_state(self) -> tuple[bool, bool]:
        """
        Check motion state and detect edges.
        Returns: (motion_started, motion_stopped)
        
        Works for both RCWL-0516 and RD-03D with same interface.
        """
        if not self.enabled or not IS_PI:
            return False, False
        
        if self.radar_model == "RCWL-0516":
            return self._check_rcwl0516()
        elif self.radar_model == "RD-03D":
            return self._check_rd03d()
        
        return False, False
    
    def _check_rcwl0516(self) -> tuple[bool, bool]:
        """
        Check RCWL-0516 motion state via GPIO.
        Returns: (motion_started, motion_stopped)
        """
        current_state = GPIO.input(self.radar_pin)
        
        motion_started = (current_state == GPIO.HIGH and self._last_gpio_state == GPIO.LOW)
        motion_stopped = (current_state == GPIO.LOW and self._last_gpio_state == GPIO.HIGH)
        
        # Update motion active state for LED
        if motion_started:
            self._motion_active = True
        elif motion_stopped:
            self._motion_active = False
        
        self._last_gpio_state = current_state
        return motion_started, motion_stopped
    
    @staticmethod
    def _std_dev(values) -> float:
        """Standard deviation of a list of numbers."""
        if len(values) < 2:
            return 0.0
        mean = sum(values) / len(values)
        variance = sum((v - mean) ** 2 for v in values) / len(values)
        return math.sqrt(variance)

    def _check_rd03d(self) -> tuple[bool, bool]:
        """
        Check RD-03D motion state via serial.
        Returns: (motion_started, motion_stopped)
        
        Uses a stability filter to reject false triggers from the Kalman
        filter's oscillating distance estimates on static objects.
        Requires N consecutive in-range readings with low distance variance
        before confirming a target is present.
        """
        if not self._rd:
            return False, False
        
        try:
            data = self._rd.OutputDump()
            # OutputDump returns: (x, y, dist, angle, mode, raw_dist)
            dist = data[2]
            
            # Track consecutive in-range readings
            in_range = (0 < dist <= self._max_range)
            if in_range:
                self._consecutive_valid += 1
                self._recent_dists.append(dist)
            else:
                self._consecutive_valid = 0
                self._recent_dists.clear()
            
            # Only confirm presence after enough consecutive stable readings
            if (self._consecutive_valid >= RD03D_CONSECUTIVE_READINGS_REQUIRED
                    and len(self._recent_dists) >= RD03D_CONSECUTIVE_READINGS_REQUIRED):
                sd = self._std_dev(list(self._recent_dists))
                if sd <= RD03D_MAX_DISTANCE_STD_DEV:
                    self._last_valid_time = time.time()
                    self._last_distance = dist
            
            # Determine current state based on timeout
            time_since_valid = time.time() - self._last_valid_time
            currently_present = (time_since_valid < self._timeout) if self._last_valid_time > 0 else False
            
            # Detect edges
            motion_started = currently_present and not self._target_present
            motion_stopped = not currently_present and self._target_present
            
            # Update state
            if motion_started:
                self._motion_active = True
            elif motion_stopped:
                self._motion_active = False
            
            self._target_present = currently_present
            
            return motion_started, motion_stopped
            
        except Exception as e:
            logger.error(f"RD-03D read error: {e}")
            return False, False
    
    def is_motion_active(self) -> bool:
        """Get current motion active state (for LED display)."""
        return self._motion_active
    
    def get_current_state(self) -> bool:
        """Get raw current state (HIGH = motion active)."""
        if not self.enabled or not IS_PI:
            return False
        
        if self.radar_model == "RCWL-0516":
            return GPIO.input(self.radar_pin) == GPIO.HIGH
        elif self.radar_model == "RD-03D":
            return self._target_present
        
        return False
    
    def get_last_distance(self) -> float:
        """Get last valid distance reading (RD-03D only)."""
        return self._last_distance
