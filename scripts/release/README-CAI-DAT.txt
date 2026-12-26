Manga Translator Extension — Hướng dẫn cài đặt & cập nhật nhanh
================================================================

1. Cài lần đầu (không cần cài Node.js hay Rust):
   - Giải nén toàn bộ file ZIP vào một thư mục cố định (ví dụ: C:\MangaTranslator-Extension).
   - Mở Chrome, vào địa chỉ: chrome://extensions
   - Bật "Developer mode" (Chế độ nhà phát triển) ở góc trên bên phải.
   - Bấm "Load unpacked" (Tải tiện ích đã giải nén) và chọn thư mục "dist" bên trong thư mục vừa giải nén.

2. Tự động cập nhật khi có phiên bản mới:
   - Bấm đúp file "update-extension.bat" ngay cạnh thư mục "dist".
   - Script sẽ tự kiểm tra bản mới nhất trên GitHub Releases, xác thực SHA-256 và cập nhật thư mục "dist".
   - Xong, vào chrome://extensions bấm nút Reload (vòng tròn) của Manga Translator và F5 tab truyện.

Lưu ý:
- Giữ nguyên thư mục này (không xoá sau khi cài vì Chrome đọc trực tiếp từ thư mục "dist").
- Extension vẫn cần server local chạy trên máy (xem README.md của repo).
