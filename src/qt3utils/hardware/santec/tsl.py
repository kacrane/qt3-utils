"""
Santec TSL lasers behind a Santec OSU-110 optical switch (TQLM), over
TCP sockets through pyvisa. Moved here from the qt3santec app (2026-12-18)
so QT3 Microscope's Santec drawer and sweep tab use it without the app.
Addresses come from the caller (QT3 Microscope: TQLM.yaml santec:).
"""

import time


class SantecController:
    """The OSU-110 optical switch and the TSL lasers behind it.

    switch_ip/switch_port: the switch (it takes SCPI :ROUT <n>). lasers: list
    of {name, ip, switch_port, socket_port}. Each Santec unit serves one TCP
    client at a time, so only one program can hold them."""

    def __init__(self, switch_ip, switch_port, lasers):
        import pyvisa  # here, so importing this module needs no VISA
        self.switch_ip = str(switch_ip)
        self.switch_port = int(switch_port)
        self.laser_config = [dict(c) for c in lasers]
        self.rm = pyvisa.ResourceManager()
        self.switch = None
        self.lasers = []
        self.active_laser = None
        self.is_connected = False

    def connect(self):
        try:
            # 1. Connect Switch
            switch_addr = f'TCPIP0::{self.switch_ip}::{self.switch_port}::SOCKET'
            self.switch = self.rm.open_resource(switch_addr)
            self.switch.write_termination = '\r'
            self.switch.read_termination = '\r'
            self.switch.timeout = 3000
            self.switch.query("*IDN?") 

            # 2. Connect Lasers
            self.lasers = []
            for cfg in self.laser_config:
                addr = f"TCPIP0::{cfg['ip']}::{cfg['socket_port']}::SOCKET"
                try:
                    inst = self.rm.open_resource(addr)
                    inst.write_termination = '\r'
                    inst.read_termination = '\r'
                    inst.timeout = 3000
                    inst.write(":SYST:COMM:COD 0") # Force Legacy Mode
                    inst.write(":POW:ATT:AUT 1") # Force auto power control mode
                    
                    idn = inst.query("*IDN?").strip()
                    min_wav = float(inst.query(":WAV:MIN?"))
                    max_wav = float(inst.query(":WAV:MAX?"))
                    
                    self.lasers.append({
                        'obj': inst,
                        'name': cfg['name'],
                        'ip': cfg['ip'],
                        'port': cfg['switch_port'],
                        'min': min_wav,
                        'max': max_wav,
                        'idn': idn,
                        'lasing': inst.query(":POW:STAT?").strip() == "1",
                    })
                except Exception as e:
                    print(f"Failed to connect to laser {cfg['ip']}: {e}")

            if not self.lasers:
                raise Exception("No lasers connected successfully.")

            self.is_connected = True

            # 3. Show whichever laser the switch is already routed to
            msg = f"Connected: Switch + {len(self.lasers)} Lasers"
            try:
                port = self.read_switch_port()
                self.active_laser = next((l for l in self.lasers if l['port'] == port), None)
                msg += f" (switch on port {port})"
            except Exception as e:
                print(f"Could not read the optical switch port: {e}")
            return msg

        except Exception as e:
            self.is_connected = False
            raise e

    def read_switch_port(self):
        """Port the OSU-110 is routed to now (:ROUT?, answers e.g. "+2")."""
        reply = self.switch.query(":ROUT?").strip()
        try:
            return int(float(reply.lstrip('+')))
        except ValueError:
            raise RuntimeError(f"Optical switch gave an unexpected answer to :ROUT?: {reply!r}")

    def route_switch(self, laser):
        """Route the OSU-110 to this laser's port and check it got there.

        The OSU-110 manual's command is ":ROUT <n>" (the old "CH <n>" was ignored).
        The laser only becomes the active one (yellow/green in the laser list)
        after the switch reports the new port.
        """
        if self.switch is None:
            raise RuntimeError("Optical switch not connected.")
        port = laser['port']
        self.switch.write(f":ROUT {port}")
        time.sleep(0.2)
        actual = self.read_switch_port()
        if actual != port:
            raise RuntimeError(
                f"Optical switch did not move to port {port} for {laser['name']} "
                f"(it reports port {actual})."
            )
        self.active_laser = laser

    @staticmethod
    def _write_output(laser, on):
        """Write :POW:STAT and remember it, so the GUI can show lasing state without querying."""
        laser['obj'].write(f":POW:STAT {1 if on else 0}")
        laser['lasing'] = bool(on)

    def _ensure_output_on(self, laser):
        if laser['obj'].query(":POW:STAT?").strip() == "0":
            self._write_output(laser, True)
        else:
            laser['lasing'] = True

    # Public names for QT3 Microscope's Santec sweep.
    def write_output(self, laser, on):
        self._write_output(laser, on)

    def ensure_output_on(self, laser):
        self._ensure_output_on(laser)

    def laser_by_name(self, name):
        for laser in self.lasers:
            if laser['name'] == name:
                return laser
        return None

    def _select_best_laser(self, target_nm):
        candidates = [l for l in self.lasers if l['min'] <= target_nm <= l['max']]
        if not candidates: return None
        if len(candidates) == 1: return candidates[0]

        best_laser = None
        max_edge_dist = -1.0

        for laser in candidates:
            dist = min(target_nm - laser['min'], laser['max'] - target_nm)
            if dist > max_edge_dist:
                max_edge_dist = dist
                best_laser = laser
        return best_laser

    def check_valid_range(self, start_nm, end_nm):
        start_valid = any(l['min'] <= start_nm <= l['max'] for l in self.lasers)
        end_valid = any(l['min'] <= end_nm <= l['max'] for l in self.lasers)
        return start_valid and end_valid

    def set_wavelength(self, target_nm):
        chosen = self._select_best_laser(target_nm)
        if not chosen: raise ValueError(f"{target_nm}nm is out of range.")

        if self.active_laser != chosen:
            if self.active_laser: self._write_output(self.active_laser, False)
            self.route_switch(chosen)

        inst = chosen['obj']
        inst.write(f":WAV {target_nm}")
        self._ensure_output_on(chosen)

    def set_power(self, power_value):
        """Set the optical output power level.
        
        Args:
            power_value: Power level in dBm (range: -15 to +13 dBm)
        
        Raises:
            ValueError: If power value is out of valid range
            RuntimeError: If no laser is available
        """
        if not self.lasers:
            raise RuntimeError("No lasers connected.")
        
        # Validate power range: -15dBm to +13dBm
        if power_value < -15.0 or power_value > 13.0:
            raise ValueError(f"Power must be between -15 and +13 dBm. Got {power_value} dBm.")
        
        # Use active laser if available, otherwise use first laser
        if self.active_laser:
            inst = self.active_laser['obj']
        else:
            # If no active laser, use first available laser
            inst = self.lasers[0]['obj']
            # Switch to this laser
            self.route_switch(self.lasers[0])
        
        # Set power using Legacy mode command :POW
        inst.write(f":POW {power_value}")
        
        # Ensure power is on
        self._ensure_output_on(self.active_laser)

    def _output_laser(self):
        """Active laser, or the first laser (routed through the switch) if none is active yet."""
        if not self.lasers:
            raise RuntimeError("No lasers connected.")
        if not self.active_laser:
            self.route_switch(self.lasers[0])
        return self.active_laser

    def get_output(self):
        """True if the active laser's optical output is on."""
        if not self.active_laser:
            return False
        on = self.active_laser['obj'].query(":POW:STAT?").strip() == "1"
        self.active_laser['lasing'] = on
        return on

    def set_output(self, on):
        """Turn the active laser's optical output on or off."""
        self._write_output(self._output_laser(), on)
        return self.get_output()

    def check_continuous_range(self, start_nm, end_nm):
        """Check if start and end wavelengths are within a single laser's range.
        Returns the laser object if valid, None otherwise."""
        for laser in self.lasers:
            if laser['min'] <= start_nm <= laser['max'] and laser['min'] <= end_nm <= laser['max']:
                return laser
        return None

    def configure_continuous_sweep(self, laser, start_nm, stop_nm, speed_nm_per_s, mode):
        """Configure continuous sweep parameters on a specific laser.
        
        Args:
            laser: Laser dictionary object
            start_nm: Start wavelength in nm
            stop_nm: Stop wavelength in nm
            speed_nm_per_s: Sweep speed (1, 2, 5, 10, 20, 50, 100, or 200 nm/s)
            mode: Sweep mode (1=one-way continuous, 3=two-way continuous)
        """
        valid_speeds = [1, 2, 5, 10, 20, 50, 100, 200]
        if speed_nm_per_s not in valid_speeds:
            raise ValueError(f"Speed must be one of {valid_speeds} nm/s")
        
        if mode not in [1, 3]:
            raise ValueError("Mode must be 1 (one-way) or 3 (two-way)")
        
        inst = laser['obj']
        
        # Switch to this laser if not already active
        if self.active_laser != laser:
            if self.active_laser: self._write_output(self.active_laser, False)
            self.route_switch(laser)
        
        # Configure sweep parameters
        inst.write(f":WAV:SWE:STARt {start_nm}")
        inst.write(f":WAV:SWE:STOP {stop_nm}")
        inst.write(f":WAV:SWE:SPE {speed_nm_per_s}")
        inst.write(f":WAV:SWE:MOD {mode}")
        
        # Ensure power is on
        self._ensure_output_on(laser)

    def start_continuous_sweep(self, laser):
        """Start continuous sweep on a laser."""
        inst = laser['obj']
        inst.write(":WAV:SWE 1")

    def start_repeat_sweep(self, laser):
        """Start repeat scan on a laser."""
        inst = laser['obj']
        inst.write(":WAV:SWE:REP")

    def stop_continuous_sweep(self, laser):
        """Stop continuous sweep on a laser."""
        inst = laser['obj']
        inst.write(":WAV:SWE 0")

    def get_sweep_status(self, laser):
        """Get current sweep status.
        
        Returns:
            0: Stopped
            1: Running
            3: Standing by trigger
            4: Preparation for sweep start
        """
        inst = laser['obj']
        status = inst.query(":WAV:SWE?").strip()
        # Handle both legacy and SCPI responses
        try:
            return int(status)
        except ValueError:
            # SCPI format might have + prefix
            return int(status.lstrip('+'))

    def close(self):
        for laser in self.lasers:
            try: laser['obj'].write(":POW:STAT 0"); laser['obj'].close()
            except: pass
        if self.switch:
            try: self.switch.close()
            except: pass
