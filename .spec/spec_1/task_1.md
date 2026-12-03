# Task 1 Market Data และ Watchlist

เริ่มจากโมดูล `market_data` เพื่อให้กราฟกับ Strategy Runner ใช้ข้อมูลแท่งชุดเดียวกัน ตั้งขอบเขตถึงการเฝ้าตลาดและแสดงความพร้อมของข้อมูล งานตรวจข้อจำกัดบัญชีและ feed ทำคู่ขนานได้ [สเปกหลัก](spec.md)

## Logic

- [ ] กำหนด `WatchItem`, `MarketSnapshot` และข้อมูลแท่งปิดที่ส่งต่อให้กลยุทธ์ โดยต่อยอด `Symbol`, `Candle`, `CandleSeries` และ broker clock เดิม ใช้ `active_id + timeframe` สำหรับราคา และ `active_id + product` สำหรับ payout, eligibility และ expiry แยกเวลาปิดแท่งจากเวลาที่ worker ได้รับข้อมูล
- [ ] ทำตัวอ่าน fixture และตัวอ่าน broker จาก `IQOptionClient.get_candles()` ด้วยสัญญาข้อมูลเดียวกัน เก็บ cache ตาม key ตรวจแท่งซ้ำ/ขาด/ผิดลำดับ และรายงาน `WARMING_UP`, `READY` หรือ `STALE` ตามเวลาของแหล่งข้อมูล
- [ ] สร้าง Watch manager บน `BrokerWorker` เดิม ให้ตาราง Watch และกราฟแชร์ cache จัด polling แบบจำกัดคำขอ ให้หนึ่งคู่ที่ช้าหรือถูก rate limit พักตาม backoff โดยคู่ที่เหลือยังอัปเดตได้ เก็บ Watch ลง SQLite และโหลดคืนหลังเปิดใหม่
- [ ] วางขอบเขตข้อมูลย้อนหลังตั้งแต่ต้น ปัจจุบัน `get_candles()` ดึงชุดล่าสุดสูงสุด 500 แท่งจาก broker time ให้เริ่ม Replay จาก fixture/ไฟล์ชุดข้อมูลที่ตรวจได้ พร้อมระบุช่วงและแหล่งที่มา งานยืนยันการดึงย้อนหลังและข้อมูล payout ทำแยกจากการขึ้น UI
- [ ] รัน regression ของ GUI, candle และ manual order ตามคำสั่งใน README ก่อนเริ่มเปลี่ยน flow บันทึกผลไว้ใช้เทียบหลังรวม Watch manager [คู่มือทดสอบ](../../README.md)

จุดต่อจากของเดิมอยู่ที่ [IQOptionClient](../../src/nsl_iqoption/client.py), [models](../../src/nsl_iqoption/models.py), [BrokerWorker](../../src/nsl_iqoption/gui_worker.py) และ [DesktopSnapshot](../../src/nsl_iqoption/gui_state.py)

## UI

- [ ] แยก Markets และ Dashboard จาก Workspace เดิม ใช้ตารางตลาดและตัวกรองเดิม เพิ่ม `Add to Watch` / `Remove` และแถวแสดงคู่ ผลิตภัณฑ์ ราคา เวลาอัปเดต และสถานะข้อมูล
- [ ] ใช้กราฟเดิมแสดงข้อมูลจาก cache ของแถวที่เลือก ให้สลับคู่และ timeframe ได้โดย Watchlist ยังทำงานเพิ่มข้อมูลต่อ และแสดงเหตุผลเมื่อข้อมูลยังไม่พร้อม

## เกณฑ์ตรวจรับ

- [ ] เปิดแอปด้วย fixture อย่างน้อย 5 คู่ เพิ่ม/ถอด Watch แล้วเปิดแอปใหม่เพื่อยืนยันว่ารายการถูกเก็บ คู่ที่ถูกถอดหยุดรับข้อมูลเมื่อไม่มีผู้ใช้อื่น ส่วนคู่ที่เหลือยังทำงาน
- [ ] Binary/Turbo ของ `active_id` เดียวกันแชร์การโหลดราคาแต่แสดง payout/expiry ของแต่ละผลิตภัณฑ์ ทดสอบแท่งซ้ำ ช่องว่าง ข้อมูลเก่า และ feed ที่ตอบช้า
- [ ] สลับคู่ในกราฟและแท็บระหว่างโหลดข้อมูลแล้ว UI ยังตอบสนอง Manual ticket และ Orders เดิมใช้ได้ จากนั้นเริ่ม [Task 2](task_2.md)
