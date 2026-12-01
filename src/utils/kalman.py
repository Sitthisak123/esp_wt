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
        self._H_T = self.H.T.copy()
        self._I9 = np.eye(9, dtype=float)
        self._F = np.eye(9, dtype=float)
        self._Q = np.zeros((9, 9), dtype=float)
        self._z = np.zeros((6, 1), dtype=float)
        
        # R: Measurement Noise (สัญญาณรบกวนจากการอ่าน Memory) 
        # ปรับเพิ่มตัวเลขถ้าเป้าแกว่งมาก, ปรับลดถ้าเป้านิ่งอยู่แล้ว
        self.R = np.eye(6, dtype=float)
        self.R[0:3, 0:3] *= 0.5   # ความคลาดเคลื่อนของตำแหน่ง
        self.R[3:6, 3:6] *= 12.0  # ปรับเพิ่มเป็น 12.0 เพื่อกรองความเร็ว sub-tick jitter ให้เนียนนิ่ง
        self._R_work = self.R.copy()
        
        self.last_time = time.time()

    def _predict_step(self, dt):
        """Predict state forward by dt seconds using in-place pre-allocated F and Q matrices."""
        F = self._F
        Q = self._Q
        half_dt2 = 0.5 * (dt * dt)
        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt3 * dt
        dt5 = dt4 * dt
        accel_variance = 4.0

        q_pp = (dt5 / 20.0) * accel_variance
        q_pv = (dt4 / 8.0) * accel_variance
        q_pa = (dt3 / 6.0) * accel_variance
        q_vv = (dt3 / 3.0) * accel_variance
        q_va = (dt2 / 2.0) * accel_variance
        q_aa = dt * accel_variance

        for i in range(3):
            F[i, i + 3] = dt
            F[i, i + 6] = half_dt2
            F[i + 3, i + 6] = dt
            Q[i, i] = q_pp
            Q[i, i + 3] = q_pv
            Q[i, i + 6] = q_pa
            Q[i + 3, i] = q_pv
            Q[i + 3, i + 3] = q_vv
            Q[i + 3, i + 6] = q_va
            Q[i + 6, i] = q_pa
            Q[i + 6, i + 3] = q_va
            Q[i + 6, i + 6] = q_aa

        self.x = F @ self.x
        self.P = (F @ self.P @ F.T) + Q

    def _update_step(self, pos, vel, R):
        """Apply Kalman measurement update using pre-allocated buffers."""
        z = self._z
        z[0, 0] = pos[0]
        z[1, 0] = pos[1]
        z[2, 0] = pos[2]
        z[3, 0] = vel[0]
        z[4, 0] = vel[1]
        z[5, 0] = vel[2]

        y = z - (self.H @ self.x)
        S = self.H @ self.P @ self._H_T + R
        K = self.P @ self._H_T @ np.linalg.inv(S)

        self.x = self.x + (K @ y)
        self.P = (self._I9 - (K @ self.H)) @ self.P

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
            
        self._predict_step(dt)
        self._update_step(pos, vel, self.R)
        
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

        self._predict_step(dt)

        # 2. UPDATE (เลือก Measurement และปรับแต่ง R Matrix ตามความสดใหม่ของ RAW Tick)
        raw_valid = raw_vel and (abs(raw_vel[0]) > 0.01 or abs(raw_vel[1]) > 0.01 or abs(raw_vel[2]) > 0.01)
        pos_valid = pos_vel and (abs(pos_vel[0]) > 0.01 or abs(pos_vel[1]) > 0.01 or abs(pos_vel[2]) > 0.01)
        
        R = self._R_work
        if is_raw_fresh and is_new_raw_tick and raw_valid:
            # Anchor Mode: มี Tick สดใหม่จาก Rigid Body Physics
            chosen_v = raw_vel
            r_vel = 3.0  # Trust RAW Anchor
        elif pos_valid:
            # Sub-tick Injection Mode / Stale Degradation: เติมเต็มความลื่นไหลด้วย POS Vel
            chosen_v = pos_vel
            r_vel = 8.0  # Smooth Sub-tick Injection
        elif raw_valid:
            chosen_v = raw_vel
            r_vel = 12.0
        else:
            chosen_v = (self.x[3,0], self.x[4,0], self.x[5,0])
            r_vel = 50.0
        R[3, 3] = r_vel
        R[4, 4] = r_vel
        R[5, 5] = r_vel

        self._update_step(pos, chosen_v, R)

        smoothed_pos = (self.x[0,0], self.x[1,0], self.x[2,0])
        smoothed_vel = (self.x[3,0], self.x[4,0], self.x[5,0])
        smoothed_acc = (self.x[6,0], self.x[7,0], self.x[8,0])

        # Stage 3 Acceleration Damping (จำกัดความเร่งไม่ให้เกิน 25.0 m/s^2 ป้องกันเป้ากระตุกสะบัด)
        a_mag = math.hypot(*smoothed_acc)
        if a_mag > 25.0:
            scale_a = 25.0 / a_mag
            smoothed_acc = (smoothed_acc[0] * scale_a, smoothed_acc[1] * scale_a, smoothed_acc[2] * scale_a)

        return smoothed_pos, smoothed_vel, smoothed_acc