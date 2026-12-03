# Task 4 Practice Auto กับ broker จำลอง

ต่อเส้นทางส่งคำสั่งครบตั้งแต่ Review จนถึง settlement และทดสอบ race condition กับ broker จำลองก่อนเปิดให้ใช้บัญชี Practice จริง ใช้ผล Replay และ Observe ของ Task 2–3 สำหรับทดสอบการอนุญาตเปิดแผน [Task 3](task_3.md) · [สเปกหลัก](spec.md)

## Logic

- [x] เพิ่ม `execution` และคิวระดับบัญชี เลือก candidate ตาม cutoff แล้วตามลำดับรับเข้าคิว ตรวจผล Replay/Observe ของ plan version ปัจจุบัน ค่าที่ Review และ Practice balance ID ใน worker รวมถึงกรณีเรียก worker ตรง
- [x] เพิ่ม migration สำหรับเชื่อม `signal_id`, plan/version และ order ID ใช้ unique key ตามสเปก จอง exposure และบันทึก intent แบบ atomic ก่อนส่ง ประสานกับ trade lock และ journal เดิม นับรายการ Manual ที่มองเห็นกับคำสั่งที่ยังไม่ทราบผลในวงเงินร่วม
- [x] ต่อ `prepare_order`/`submit_order` เดิมให้ Auto ใช้ balance ID ที่ผู้ใช้อนุญาต ตรวจซ้ำก่อนส่งจริงหลังงาน I/O ที่ต้องรอ เช่น refresh balance/eligibility กำหนดจุดเริ่มส่งชัดเจนให้ Pause/Stop All หยุดงานที่ค้างคิวได้แม้ worker กำลังรอ broker ตอบ
- [x] ใช้ journal เดิมกับ acknowledgement, settlement และ reconcile ให้ recover `SUBMITTING` เป็น `UNKNOWN` ตามหลักฐาน พัก Auto ทั้งบัญชีเมื่อมีออเดอร์ไม่ชัดเจน และให้การเปิดแอปใหม่อยู่ในสถานะพัก เก็บยอดที่จอง/ออเดอร์ค้างและผลรายวันจากข้อมูลล่าสุดก่อน Resume
- [x] ให้ขอบเขตรอบทดสอบตรวจได้จาก worker ทั้งเวลา จำนวนออเดอร์ และวงเงิน หยุดส่งเมื่อถึงขอบเขต แต่ยังรับ settlement ของคำสั่งที่เริ่มส่งแล้ว

จุดต่อหลักอยู่ที่ [BrokerWorker](../../src/nsl_iqoption/gui_worker.py), [client](../../src/nsl_iqoption/client.py) และ [OrderJournal](../../src/nsl_iqoption/journal.py)

## UI

- [x] ทำ Review & Start Practice ให้เห็นแผนเวอร์ชันที่จะเปิด ผล Replay/Observe, บัญชี, stake, expiry, payout ขั้นต่ำ, วงเงิน และขอบเขตรอบ ปุ่มเปิดระบุเหตุผลเมื่อยังทำรายการไม่ได้
- [x] เพิ่ม Pause/Resume, Stop All และสถานะรอบใน Dashboard ให้ Orders แยก Manual/Auto ย้อนกลับไป `signal_id` ได้ แสดง `UNKNOWN`, เหตุที่พัก และปุ่ม reconcile โดยใช้ Order history เดิม

## เกณฑ์ตรวจรับ

- [x] จำลองสัญญาณจากสองคู่ที่แข่งวงเงินเดียวกัน ทั้งกรณีวงเงินพอให้สองออเดอร์ค้างพร้อมกันและกรณีอนุญาตได้เพียงหนึ่ง ทดสอบ duplicate event, แผนเวอร์ชันเก่า, balance เปลี่ยน, cutoff ผ่านระหว่างรอคิว และเรียก worker ข้าม UI
- [x] กด Stop All ระหว่าง refresh และระหว่างรอ acknowledgement ยืนยันว่า intent ก่อนจุดเริ่มส่งถูกหยุด ส่วนรายการที่เริ่มส่งแล้วลง journal ถูกต้อง ทดสอบ process ตาย, เปิดใหม่, event ซ้ำและกลับลำดับ, และ reconcile โดยไม่ส่งซ้ำ
- [x] เปิดฐาน SQLite แบบเดิมแล้ว migrate ได้ ประวัติของ Manual และคำสั่ง CLI เดิมยังใช้งานได้ เมื่อผ่านจึงเริ่ม [Task 5](task_5.md) ตามความพร้อมของบัญชี

ทดสอบด้วย `.venv/bin/python tests/run_use_cases.py` ครอบคลุม socket ของ broker จำลอง, journal recovery และการเดิน UI จาก Review ไปถึง Orders. การยืนยันบัญชีจริงและ pilot หลายคู่ติดตามใน Task 5.
