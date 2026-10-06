# 🚀 HYBRID SENSOR FUSION ENGINE SPECIFICATION
**Air Target Kinematics & High-Frequency Lead Mark System**

---

## 📌 Architecture Diagram

```
┌────────────────────────────────────────────────────────────────────────┐
│                        HYBRID SENSOR FUSION ENGINE                     │
├─────────────────────────────────────┬──────────────────────────────────┤
│        High-Frequency Branch        │       Ground-Truth Anchor        │
│          (POS Vel @ 60-144Hz)       │       (RAW Vel @ ~30-44Hz)       │
│   • Unique Tick Tracker             │   • Rigid-body Physics Vector    │
│   • Moving Linear Regression        │   • Stale Detector (dt > 0.15s)  │
│   • 0.008m Duplicate Frame Gate     │   • Distance Gate (> 2,500m)     │
└──────────────────┬──────────────────┴──────────────────┬───────────────┘
                   │                                     │
                   ▼                                     ▼
        ┌────────────────────────────────────────────────────────┐
        │        Asynchronous Kinematic Kalman Filter            │
        │  • Sub-tick frames: Inject POS Vel (Smooth 60+ Hz)     │
        │  • Fresh RAW tick : Anchor Update (Zero drift)         │
        │  • Damped Acceleration: Max 25 m/s² (No ballistic jump)│
        └───────────────────────────┬────────────────────────────┘
                                    │
                                    ▼
        ┌────────────────────────────────────────────────────────┐
        │             Dual Visual Presentation (HUD)             │
        │  🎯 Primary Lead Mark : [HYBRID] (ลื่น 60+ Hz สนิท)     │
        │  🔵 Alt Lead Mark     : ALT [POS] (วาดเปรียบเทียบสด)    │
        └────────────────────────────────────────────────────────┘
```

---

## 🧠 System Overview & Core Objectives

1. **ปัญหาเดิมของ RAW Velocity (จาก Rigid-body Physics)**:
   - ที่ระยะใกล้ (< 1,500m) มีความถี่ประมาณ 30–44 Hz
   - ที่ระยะไกล (> 2,500m ถึง 5,000m+) เกมจะลด LOD ของ Physics ลงเหลือเพียง **1.8 Hz** ทำให้ Lead Mark กระตุกเป็นช่วงๆ
   - ในโหมดบางโหมด เช่น Test Drive ตัวแปรบาง Offset อาจค้างหรือมีสถานะ Stale

2. **บทบาทของ Position Velocity (POS Vel 4-Stage Denoise)**:
   - คำนวณจากพิกัดตำแหน่งจริง ($P$) ซึ่งอัปเดตต่อเนื่องทุกเฟรมการเรนเดอร์ (60–144 Hz)
   - กรอง Duplicate Frames ($25.3\%$ ที่พิกัดไม่ขยับเกิน $8\text{ mm}$)
   - คำนวณความเร็วด้วย **Moving Linear Regression (Closed-form Least Squares)**
   - ความคลาดเคลื่อนเทียบกับ Ground Truth ต่ำกว่า $0.5\%$ ($\Delta < 2.5\text{ km/h}$)

3. **กลไกการทำงานของ Hybrid Sensor Fusion**:
   - **Sub-tick Injection**: ในจังหวะระหว่าง Tick ของ RAW Vel (Sub-tick frames) ตัวกรอง Kalman จะได้รับ `pos_vel` เพื่อขับเคลื่อนการพยากรณ์ตำแหน่งล่วงหน้าอย่างลื่นไหลต่อเนื่อง
   - **Ground-Truth Anchor**: เมื่อมี Tick ใหม่ของ `raw_vel` มาถึง ระบบจะปรับปรุงสมอ (Anchor Update) เพื่อขจัดปัญหาความเร็วสะสมคลาดเคลื่อน (Zero Drift)
   - **Smooth Dynamic Degradation**: หาก RAW Vel ไม่ขยับเกิน $0.15\text{s}$ หรือระยะเป้าหมายเกิน $2,500\text{m}$ ระบบจะสลับมารันด้วย POS Vel $100\%$ แบบไร้รอยต่อ
   - **Damped Acceleration Limit**: จำกัดความเร่ง $a \le 25.0\text{ m/s}^2$ เพื่อไม่ให้พจน์วิถีกระสุน $0.5 \cdot a \cdot t_{\text{tof}}^2$ ขยายแรงสั่นบนจอ
   - **Adaptive 1€ Filter**: กรองพิกัดเป้าหมาย 2D บนจอแบบปรับตัวตามความเร็ว ขจัดอาการสั่นระดับ Sub-pixel ในขณะที่ยังคงตอบสนองการหักเลี้ยวทันที (Zero Lag)

---

## 📐 Mathematical Formulation

### 1. Moving Linear Regression (Stage 2 Denoise)
สำหรับประวัติจุดพิกัด $N$ จุดล่าสุด $(t_i, P_i)$ ในกรอบเวลา $\le 0.16\text{s}$:
$$\bar{t} = \frac{1}{N} \sum_{i=1}^N t_i$$
$$V = \frac{\sum_{i=1}^N (t_i - \bar{t}) P_i}{\sum_{i=1}^N (t_i - \bar{t})^2}$$

### 2. Asynchronous Kalman Measurement Update
State Vector:
$$x = [X, Y, Z, V_x, V_y, V_z, A_x, A_y, A_z]^T$$

- **กรณี Fresh RAW Tick**:
  $$z = [P_x, P_y, P_z, V_{\text{raw},x}, V_{\text{raw},y}, V_{\text{raw},z}]^T, \quad R_{\text{vel}} = 3.0 \cdot I_3$$
- **กรณี Sub-tick (POS Injection)**:
  $$z = [P_x, P_y, P_z, V_{\text{pos},x}, V_{\text{pos},y}, V_{\text{pos},z}]^T, \quad R_{\text{vel}} = 8.0 \cdot I_3$$

### 3. One-Euro Adaptive Filter (Screen Coordinates)
$$\alpha = \frac{1}{1 + \frac{\tau}{dt}}, \quad \tau = \frac{1}{2\pi (f_{c,\text{min}} + \beta \cdot |\dot{x}|)}$$
- $f_{c,\text{min}} = 1.5\text{ Hz}$ (นิ่งสนิทเมื่อบินตรง)
- $\beta = 0.015$ (ตามเป้าทันทีเมื่อเป้าหักเลี้ยวเร็ว)

---

## 🎯 HUD / Presentation Specification
- **Primary Lead Mark**: ป้ายกำกับ `[HYBRID]` (หรือ `[HYBRID 60Hz]`) สีแดง/ชมพู ลื่นไหล 60+ FPS
- **Alt Lead Mark**: ป้ายกำกับ `ALT [POS]` สีฟ้า Cyan แสดงเคียงข้างเพื่อเปรียบเทียบความเสถียรสดในเกม
- **Dashboard Display**: แสดงข้อมูล `SRC: HYBRID (RAW+POS)` พร้อมค่า $\Delta\text{spd}$ แบบ Real-time
