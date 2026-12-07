# Cổng Tải Admin (`admin-download-portal`)

Trang web nội bộ siêu gọn: chỉ hiển thị và cho phép tải file sau khi nhập đúng **Mã Admin** (mặc định `290510`, kiểm tra hoàn toàn trên server).

## 1. Cách sử dụng trên Windows
1. Chép các file `.apk` / `.zip` bạn muốn chia sẻ vào thư mục `downloads\`.
2. Nhấp đúp chạy `start_windows.bat`.
3. Truy cập từ các máy cùng mạng LAN bằng địa chỉ IP của máy chạy server (ví dụ `http://192.168.1.40:8080` nếu chạy trên PC này, hoặc `http://192.168.36.67:8080` nếu chạy trên máy `192.168.36.67`).
4. Nhập mã Admin `290510` → bấm **Mở Khóa** → bấm **Tải xuống** ở từng file.

> **Lưu ý Windows Firewall:** Nếu máy khác trong mạng LAN chưa vào được cổng `8080`, mở PowerShell (Run as Administrator) và chạy:
> `netsh advfirewall firewall add rule name="Admin Download Portal 8080" dir=in action=allow protocol=TCP localport=8080`

## 2. Cách chạy trên máy khác (ví dụ `192.168.36.67`)
Copy nguyên thư mục `admin-download-portal` sang máy `192.168.36.67` rồi chạy 1 trong 2 lệnh:
- Dùng Node.js: `node server.js`
- Dùng Python 3 (Linux / Termux / VPS): `python3 server.py`

## 3. Đổi mã Admin hoặc cổng
Mở `config.json` và sửa `admin_code` hoặc `port`, sau đó khởi động lại server.
