## Sửa lỗi

**Không còn cắt giữa từ tiếng Việt khi dàn chữ**

- Trước đây, từ nào rộng hơn bong bóng ở font đang chọn bị cắt theo từng ký tự
  (ví dụ một từ dài bị xuống dòng thành "Cuo" / "p á!?"). Giờ bộ dàn chữ
  (Rust/WASM) thử giảm font trước để giữ nguyên cả từ; chỉ cắt ký tự khi không
  còn size nào trong khoảng cho phép giữ nguyên từ.

**Không còn chữ lòi ra khỏi bong bóng thoại**

- Mỗi dòng chữ giờ bị giới hạn theo điểm hẹp nhất của viền bong bóng mà nó thực
  sự đi qua (dải ink của dòng, với cả block được căn giữa theo chiều dọc), thay vì
  chỉ đo ở tâm dòng. Nhờ đó chữ co font vừa đủ để chạm viền bong bóng thì dừng,
  không đè lên viền và cũng không bị thu nhỏ quá mức.

## Chi tiết kỹ thuật

- `extension/core/src/layout.rs`:
  - `fit_text` chạy vòng tìm font với `allow_chunk=false` trước, chỉ bật cắt ký tự
    (`chunk_token`) khi không size nào giữ nguyên từ — fallback cuối cùng vẫn giữ
    nguyên để xử lý từ dài vô lý.
  - `line_caps` với contour `slice_widths` lấy min của `width_at` trên 5 điểm của
    dải ink thực của từng dòng thay vì một mẫu ở tâm.
- Test: `cargo test` 27 pass (4 test mới), `vitest run` 483 pass (25 file, 3 test
  mới), `tsc --noEmit` sạch.
