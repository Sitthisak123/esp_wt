import numpy as np
import time
import math

class OneEuroFilter2D:
    """
    Adaptive low-pass filter (1€ Filter) for smooth 2D screen coordinate tracking.
    Eliminates sub-pixel jitter during steady motion while maintaining zero lag during fast maneuvers.
    Reference: Casiez et al., CHI 2012 (1€ Filter: A Simple Speed-based Low-pass Filter for Noisy Input)
    """
    def __init__(self, min_cutoff=1.5, beta=0.015, d_cutoff=1.0):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self.x_prev = None
        self.y_prev = None
        self.dx_prev = 0.0
        self.dy_prev = 0.0
        self.t_prev = None

    def _alpha(self, cutoff, dt):
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def filter(self, x, y, t):
        if self.t_prev is None:
            self.x_prev = float(x)
            self.y_prev = float(y)
            self.dx_prev = 0.0
            self.dy_prev = 0.0
            self.t_prev = float(t)
            return float(x), float(y)

        dt = float(t) - self.t_prev
        if dt <= 0.0001:
            return self.x_prev, self.y_prev
        if dt > 0.4:  # Frame gap too large (target lost / respawn), reset filter state
            self.x_prev = float(x)
            self.y_prev = float(y)
            self.dx_prev = 0.0
            self.dy_prev = 0.0
            self.t_prev = float(t)
            return float(x), float(y)

        # 1. First-order derivative of motion
        dx = (x - self.x_prev) / dt
        dy = (y - self.y_prev) / dt

        # 2. Filter derivative with fixed cutoff (d_cutoff)
        a_d = self._alpha(self.d_cutoff, dt)
        dx_hat = a_d * dx + (1.0 - a_d) * self.dx_prev
        dy_hat = a_d * dy + (1.0 - a_d) * self.dy_prev

        # 3. Dynamic cutoff based on filtered speed (hypot)
        speed = math.hypot(dx_hat, dy_hat)
        cutoff = self.min_cutoff + self.beta * speed
        a = self._alpha(cutoff, dt)

        # 4. Filtered screen positions
        x_filt = a * x + (1.0 - a) * self.x_prev
        y_filt = a * y + (1.0 - a) * self.y_prev

        self.x_prev = x_filt
        self.y_prev = y_filt
        self.dx_prev = dx_hat
        self.dy_prev = dy_hat
        self.t_prev = float(t)

        return x_filt, y_filt


class KinematicKalmanFilter:
    def __init__(self, init_pos, init_vel):
        """
        ระบบติดตามเป้าหมาย 3 มิติ (พิกัด X, Y, Z | ความเร็ว VX, VY, VZ | ความเร่ง AX, AY, AZ)
        """
        # State Vector [X, Y, Z, VX, VY, VZ, AX, AY, AZ]^T
        self.x = np.array([
            init_pos[0], init_pos[1], init_pos[2],
            init_vel[0], init_vel[1], init_vel[2],
            0.0, 0.0, 0.0
        ], dtype=float).reshape(9, 1)
        
        # P: Covariance Matrix (ความไม่แน่นอนเริ่มต้น)
        self.P = np.eye(9, dtype=float) * 100.0
        
        # H: Measurement Matrix (เราวัดค่า พิกัด 3 แกน และ ความเร็ว 3 แกน)
        self.H = np.zeros((6, 9), dtype=float)
        self.H[0:3, 0:3] = np.eye(3) # สังเกตพิกัด (Position)
        self.H[3:6, 3:6] = np.eye(3) # สังเกตความเร็ว (Velocity)
        
        # R: Measurement Noise (สัญญาณรบกวนจากการอ่าน Memory) 
        # ปรับเพิ่มตัวเลขถ้าเป้าแกว่งมาก, ปรับลดถ้าเป้านิ่งอยู่แล้ว
        self.R = np.eye(6, dtype=float)
        self.R[0:3, 0:3] *= 0.5   # ความคลาดเคลื่อนของตำแหน่ง
        self.R[3:6, 3:6] *= 12.0  # ปรับเพิ่มเป็น 12.0 เพื่อกรองความเร็ว sub-tick jitter ให้เนียนนิ่ง
        
        self.last_time = time.time()

    def update(self, pos, vel):
        """
        อัปเดตข้อมูลและคืนค่า ตำแหน่งและความเร็ว ที่ถูกกรองจนสมูทแล้ว
        pos: (x, y, z), vel: (vx, vy, vz)
        """
        current_time = time.time()
        dt = current_time - self.last_time
        self.last_time = current_time
        
        if dt <= 0:
            dt = 0.01
            
        # ----------------------------------------------------
        # 1. PREDICT (พยากรณ์ตำแหน่งล่วงหน้าจากฟิสิกส์ Kinematic)
        # ----------------------------------------------------
        # F: State Transition Matrix
        F = np.eye(9, dtype=float)
        
        # Pos = Pos + Vel*dt + 0.5*Acc*dt^2
        for i in range(3):
            F[i, i+3] = dt
            F[i, i+6] = 0.5 * dt**2
            
        # Vel = Vel + Acc*dt
        for i in range(3):
            F[i+3, i+6] = dt
            
        # Q: Process Noise (โอกาสที่เป้าหมายจะหักเลี้ยว/เปลี่ยนความเร่ง)
        # ปรับเป็น 4.0 ตามฟิสิกส์อากาศพลศาสตร์ เพื่อป้องกันความเร่งกระชากหลอน
        accel_variance = 4.0
        Q = np.zeros((9, 9), dtype=float)
        for i in range(3):
            Q[i, i] = (dt**5 / 20) * accel_variance
            Q[i, i+3] = (dt**4 / 8) * accel_variance
            Q[i, i+6] = (dt**3 / 6) * accel_variance
            Q[i+3, i] = Q[i, i+3]
            Q[i+3, i+3] = (dt**3 / 3) * accel_variance
            Q[i+3, i+6] = (dt**2 / 2) * accel_variance
            Q[i+6, i] = Q[i, i+6]
            Q[i+6, i+3] = Q[i+3, i+6]
            Q[i+6, i+6] = dt * accel_variance
            
        # ทำนาย State ล่วงหน้า
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q
        
        # ----------------------------------------------------
        # 2. UPDATE (แก้ไขคำทำนายด้วยข้อมูลที่เพิ่งอ่านจาก Memory)
        # ----------------------------------------------------
        z = np.array([
            pos[0], pos[1], pos[2],
            vel[0], vel[1], vel[2]
        ]).reshape(6, 1)
        
        y = z - (self.H @ self.x)             # ค่าความคลาดเคลื่อน (Error)
        S = self.H @ self.P @ self.H.T + self.R
        K = self.P @ self.H.T @ np.linalg.inv(S) # Kalman Gain
        
        self.x = self.x + (K @ y)
        self.P = (np.eye(9) - K @ self.H) @ self.P
        
        # ส่งค่าที่สมูทแล้วกลับไปใช้งาน
        smoothed_pos = (self.x[0,0], self.x[1,0], self.x[2,0])
        smoothed_vel = (self.x[3,0], self.x[4,0], self.x[5,0])
        smoothed_acc = (self.x[6,0], self.x[7,0], self.x[8,0]) # ความเร่ง (ใช้ประยุกต์ทำ Advance Lead ได้)
        
        return smoothed_pos, smoothed_vel, smoothed_acc

    def update_hybrid(self, pos, raw_vel, pos_vel, is_raw_fresh=True, is_new_raw_tick=True):
        """
        ระบบผสานความเร็วสองทาง (Hybrid Sensor Fusion)
        - Sub-tick frames: Inject POS Vel ที่ความถี่สูง 60+ Hz
        - Fresh RAW tick: Anchor Update ยึดความเร็ว Ground Truth จากฟิสิกส์เกม (Zero Drift)
        """
        current_time = time.time()
        dt = current_time - self.last_time
        self.last_time = current_time
        
        if dt <= 0:
            dt = 0.01

        # 1. PREDICT (พยากรณ์ตำแหน่งล่วงหน้าจากฟิสิกส์ Kinematic)
        F = np.eye(9, dtype=float)
        for i in range(3):
            F[i, i+3] = dt
            F[i, i+6] = 0.5 * dt**2
            F[i+3, i+6] = dt
            
        accel_variance = 4.0
        Q = np.zeros((9, 9), dtype=float)
        for i in range(3):
            Q[i, i] = (dt**5 / 20) * accel_variance
            Q[i, i+3] = (dt**4 / 8) * accel_variance
            Q[i, i+6] = (dt**3 / 6) * accel_variance
            Q[i+3, i] = Q[i, i+3]
            Q[i+3, i+3] = (dt**3 / 3) * accel_variance
            Q[i+3, i+6] = (dt**2 / 2) * accel_variance
            Q[i+6, i] = Q[i, i+6]
            Q[i+6, i+3] = Q[i+3, i+6]
            Q[i+6, i+6] = dt * accel_variance
            
        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q

        # 2. UPDATE (เลือก Measurement และปรับแต่ง R Matrix ตามความสดใหม่ของ RAW Tick)
        raw_valid = raw_vel and any(abs(v) > 0.01 for v in raw_vel)
        pos_valid = pos_vel and any(abs(v) > 0.01 for v in pos_vel)
        
        R = self.R.copy()
        if is_raw_fresh and is_new_raw_tick and raw_valid:
            # Anchor Mode: มี Tick สดใหม่จาก Rigid Body Physics
            chosen_v = raw_vel
            R[3:6, 3:6] = np.eye(3) * 3.0  # Trust RAW Anchor
        elif pos_valid:
            # Sub-tick Injection Mode / Stale Degradation: เติมเต็มความลื่นไหลด้วย POS Vel
            chosen_v = pos_vel
            R[3:6, 3:6] = np.eye(3) * 8.0  # Smooth Sub-tick Injection
        elif raw_valid:
            chosen_v = raw_vel
            R[3:6, 3:6] = np.eye(3) * 12.0
        else:
            chosen_v = (self.x[3,0], self.x[4,0], self.x[5,0])
            R[3:6, 3:6] = np.eye(3) * 50.0

        z = np.array([
            pos[0], pos[1], pos[2],
            chosen_v[0], chosen_v[1], chosen_v[2]
        ]).reshape(6, 1)

        y = z - (self.H @ self.x)
        S = self.H @ self.P @ self.H.T + R
        K = self.P @ self.H.T @ np.linalg.inv(S)

        self.x = self.x + (K @ y)
        self.P = (np.eye(9) - K @ self.H) @ self.P

        smoothed_pos = (self.x[0,0], self.x[1,0], self.x[2,0])
        smoothed_vel = (self.x[3,0], self.x[4,0], self.x[5,0])
        smoothed_acc = (self.x[6,0], self.x[7,0], self.x[8,0])

        # Stage 3 Acceleration Damping (จำกัดความเร่งไม่ให้เกิน 25.0 m/s^2 ป้องกันเป้ากระตุกสะบัด)
        a_mag = math.hypot(*smoothed_acc)
        if a_mag > 25.0:
            scale_a = 25.0 / a_mag
            smoothed_acc = (smoothed_acc[0] * scale_a, smoothed_acc[1] * scale_a, smoothed_acc[2] * scale_a)

        return smoothed_pos, smoothed_vel, smoothed_acc