# NiyomSilp Design — Layer Studio Foundation
สถานะ: **ข้อกำหนดสถาปัตยกรรมสำหรับสาขาทดลองเท่านั้น**  
วันที่: 4 ธันวาคม 2569

เอกสารนี้กำหนดทิศทางจากโปรแกรมปรับปรุงคุณภาพภาพ ไปสู่โปรแกรมฟื้นฟูและออกแบบป้ายที่แก้ไขได้แบบไม่ทำลายต้นฉบับ (non-destructive), ใช้เลเยอร์คล้ายแนวคิดการทำงานของ Photoshop

## 1. ขอบเขตและข้อห้าม

- ทำงานเฉพาะสาขาทดลอง `work/ns-layer-studio-foundation-20261204` ซึ่งแยกจาก V1/V2 Stable
- ห้ามแก้ไฟล์ โค้ด การตั้งค่า หรือพฤติกรรมของ V1 และ V2 Stable
- ห้ามเขียนทับภาพต้นฉบับหรือผลลัพธ์ V2 ที่ผ่านการบันทึกแล้ว
- AI restoration, OCR, inpainting และ outpainting ต้องสร้างผลลัพธ์เป็นเลเยอร์/มาสก์แยก ไม่ flatten กลับเข้าต้นฉบับโดยอัตโนมัติ
- ห้ามอ้างว่าคุณภาพดีขึ้นจนกว่าจะมีชุด A/B ที่ตรวจด้วยภาพจริงและผ่านเกณฑ์
- ห้าม Merge หรือ Release โดยไม่มีการอนุมัติชัดเจน

## 2. เป้าหมายผลิตภัณฑ์

**NiyomSilp Layer Studio** มีสองโหมดที่ใช้เอกสาร/Canvas และระบบเลเยอร์เดียวกัน:
1. **AI Enhance** — ปรับปรุงภาพเดิมและส่งผลเป็น restoration layer โดยรักษาสี รูปทรง ข้อความ และ alpha
2. **AI Edit Studio** — เลือกข้อความ วัตถุ พื้นหลัง หรือบริเวณที่เสียหาย แล้วแก้ไขเป็นเลเยอร์แยก

## 3. โมเดลข้อมูลเอกสาร

เอกสารงานต้องมี:
- ขนาด Canvas เป็น pixel และหน่วยจริง (mm/cm/in), resolution/PPI
- color space, ICC profile, bit depth และ alpha mode
- รายการเลเยอร์เรียงลำดับพร้อม visibility, lock, opacity, blend mode, transform และ clipping/mask references
- ประวัติการแก้ไขแบบ undo/redo และ metadata ของแหล่งที่มา
- ลิงก์ asset แบบ relative ภายในแพ็กเกจเอกสาร พร้อมตรวจ hash และป้องกัน path traversal

รูปแบบโปรเจกต์หลักที่เสนอ: `.nsdesign` เป็นแพ็กเกจ ZIP ที่มี manifest JSON, layer assets, masks, thumbnails และ preview composite; บันทึกแบบ atomic (เขียนไฟล์ชั่วคราว ตรวจสอบ แล้วสลับชื่อ) และมี schema version/migration

## 4. ประเภทเลเยอร์

| ชนิด | เนื้อหา | แก้ไขได้ |
|---|---|---|
| Original/Raster | ภาพนำเข้าเดิม | ล็อกเป็นค่าเริ่มต้น, ไม่เขียนทับ |
| Text | Unicode text + font reference + paragraph/character style | แก้ข้อความ ฟอนต์ ขนาด สี ระยะห่าง และ transform |
| Image/Object | raster object แยกชิ้น | ย้าย หมุน ปรับขนาด ครอป และปรับภาพ |
| Shape/Vector | path, line, rectangle, ellipse และ shape | แก้ path, fill, stroke |
| Background Repair | พื้นหลังที่สร้าง/ซ่อมใหม่ | แก้/ซ่อน/เปรียบเทียบกับต้นฉบับ |
| Mask | grayscale/alpha mask | วาด แก้ feather/invert |
| Adjustment | non-destructive tonal/color adjustment | เปิด/ปิดและปรับค่า |
| Effect | stroke, shadow, glow, gradient, bevel ฯลฯ | ปรับค่าแยกจากเนื้อหา |

เลเยอร์ทุกชนิดต้องมีชื่อที่ผู้ใช้เปลี่ยนได้, eye/visibility, lock, reorder, duplicate, delete, group และ opacity. Text layer ต้องเก็บข้อความ Unicode จริง ไม่แปลงเป็นภาพจนกว่าจะ export/rasterize ตามคำสั่งผู้ใช้

## 5. การแยกข้อความจากภาพ Raster

Pipeline ที่เสนอ:
1. ตรวจจับบริเวณข้อความและสร้าง polygon/mask พร้อม confidence
2. OCR ภาษาไทย/อังกฤษ/ตัวเลขเพื่อเสนอข้อความที่ตรวจพบ
3. ให้ผู้ใช้ยืนยันและแก้ข้อความ OCR ก่อนสร้าง Text Layer
4. สร้างพื้นหลังทดแทนเฉพาะบริเวณข้อความเดิมผ่าน inpainting layer แยก
5. สร้าง Text Layer ใหม่โดยใช้ฟอนต์ที่ติดตั้งใน Windows หรือฟอนต์ที่ผู้ใช้เลือก
6. ให้ผู้ใช้ตรวจวรรณยุกต์/สระ/ตัวเลข/การตัดบรรทัดและตำแหน่งก่อนยอมรับ

ข้อกำหนด: OCR เป็นข้อเสนอ ไม่ใช่แหล่งข้อความที่เชื่อถือได้โดยอัตโนมัติ; ห้าม AI วาดข้อความไทยใหม่เป็น raster แทนข้อความจริง; ห้ามลบข้อความเดิมจนกว่าผู้ใช้ยืนยัน preview.

## 6. Background repair และ edge completion

- Inpainting ต้องทำงานเฉพาะ selection/mask ที่ผู้ใช้กำหนดและสร้างเป็น Background Repair Layer
- รักษา gradient, hue, luminance, texture, ICC และขอบวัตถุรอบบริเวณซ่อม
- Outpainting ต้องเพิ่มพื้นที่ Canvas/สร้าง layer ใหม่ โดยไม่ยืดหรือบีบภาพต้นฉบับ
- แยกโหมดเติมพื้นหลังออกจากเติมวัตถุที่ขาด; ต้อง preview ก่อน apply
- มี seam/halo/color-drift checks และปุ่มเปรียบเทียบ original/repair
- เมื่อไม่มั่นใจหรือโมเดลล้มเหลว ให้ fail-safe: ไม่แก้ภาพเดิมและเก็บผลเป็น candidate เท่านั้น

## 7. Layer Engine และการเรนเดอร์

- ใช้ scene/document model แยกจาก UI; UI ไม่เป็นเจ้าของข้อมูลภาพ
- Composite renderer ต้อง deterministic ตามลำดับ layer, transform, opacity, mask และ blend mode
- Text rendering ใช้ shaping engine ที่รองรับภาษาไทย/Unicode, glyph shaping, combining marks และ fallback fonts
- ใช้ tile-based rendering สำหรับเอกสารขนาดใหญ่; cache thumbnail/preview แยกจาก print-resolution source
- undo/redo ใช้ command/transaction model และแก้ไขแบบ atomic
- แยก preview resolution จาก export resolution; export ใช้ขนาดจริง/PPI/ICC ที่กำหนด
- เก็บ alpha แบบ straight/premultiplied ให้ชัดเจนและทดสอบ edge fringe

## 8. การส่งออก

- PNG: RGB/RGBA, alpha ที่ถูกต้อง, ICC และ DPI/PPI metadata
- TIFF: RGB/RGBA ตามข้อกำหนด, ICC, resolution และตรวจเปิดอ่านกลับ
- PDF: page size จริง, color profile/output intent ตาม pipeline ที่รองรับ
- PSD: เป็น compatibility export phase หลังจาก native layer model เสถียร; ต้องทดสอบ round-trip สำหรับ text, masks, blend modes และ effects ที่รองรับ และรายงานสิ่งที่ flatten/ไม่รองรับอย่างชัดเจน
- `.nsdesign` เป็นไฟล์ต้นฉบับที่เก็บโครงสร้างแก้ไขได้ครบ ไม่พึ่ง PSD เพื่อเก็บทุกคุณสมบัติ

## 9. แผนพัฒนาเป็นระยะ

### Phase A — Document/Layer Core
Document schema, layer tree, selection, visibility/lock/reorder, transform, groups, undo/redo, save/open `.nsdesign`, composite preview. ยังไม่เชื่อม AI.

### Phase B — Editable Typography
Text layer, Windows font enumeration, Thai shaping, text style/effects, handles, inline edit, text layer export. เพิ่ม test strings ภาษาไทยที่มีสระบน/ล่างและวรรณยุกต์.

### Phase C — Raster Separation & Background Repair
Text detection/OCR suggestion, masks, user-confirmed erase, inpainting candidate layer, background color/gradient preservation.

### Phase D — Object/Edge Repair & Outpainting
Object masks, edge repair, canvas expansion, tiled inference, seam/halo checks.

### Phase E — Restoration Integration & Print
เชื่อม Real-ESRGAN/Waifu2x/Real-CUGAN/Anime4KCPP เป็น restoration candidates; เพิ่มโมดูลเฉพาะสำหรับ OCR/inpainting/outpainting; print output QA และ PSD interoperability.

## 10. เกณฑ์รับงาน (Acceptance Gates)

1. เปิด/บันทึกโปรเจกต์แล้ว layer order, text content, font references, transforms, masks, visibility และ metadata ต้องตรงเดิม
2. ซ่อน/แสดง/ย้าย/ล็อก/ทำซ้ำ/ลบ layer ต้องไม่เปลี่ยน pixels ของ layer อื่น
3. แก้ Text Layer แล้วข้อความอื่นและพื้นหลังต้องไม่เปลี่ยน
4. ภาษาไทยต้องผ่าน shaping test สำหรับสระ/วรรณยุกต์และ fallback font
5. Background repair ต้องจำกัดอยู่ใน mask และไม่มีการเขียนทับ Original Layer
6. Outpainting ต้องไม่ scale/stretch ต้นฉบับ
7. Alpha, ICC, PPI, ขนาด pixel และ physical size ต้องผ่าน read-back verification
8. Undo/redo ต้องคืนค่า state และ composite pixel hash ตามลำดับ
9. ต้องมี synthetic tests และ visual A/B test; CI ผ่านเพียงอย่างเดียวไม่ใช่ quality certification
10. ไม่มีการแก้ V1/V2 Stable; ไม่มี merge/release โดยไม่ได้รับอนุญาต

## 11. ความเสี่ยงและการตัดสินใจทางเทคนิค

- OCR ภาษาไทยอาจอ่านผิด: ต้องมี human confirmation และแก้ข้อความได้
- การลบข้อความจาก gradient/texture อาจสร้างพื้นหลังไม่ตรง: ใช้ mask เฉพาะจุด, local color/texture constraints และ preview
- PSD ไม่รองรับทุก effect/feature แบบเทียบเท่า: ใช้ native `.nsdesign` เป็น source of truth และระบุ compatibility
- ไฟล์ขนาดใหญ่: tile rendering, streaming IO, memory budget และ cancel-safe transactions
- Font licensing: ใช้ฟอนต์ที่ผู้ใช้มีสิทธิ์ใช้งาน ไม่ bundle ฟอนต์โดยไม่มีสิทธิ์

## 12. ขอบเขตงานเริ่มต้น

เริ่ม Phase A เท่านั้น: ออกแบบและทดสอบ document/layer model ในโมดูลใหม่ที่ไม่ import หรือแก้เส้นทาง V1/V2 Stable. ก่อนเพิ่ม UI หรือ AI ต้องมี schema, serialization tests, layer operation tests และ non-destructive composite tests ผ่านก่อน.
