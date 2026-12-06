# APK Fleet Manager

Bộ công cụ mã nguồn mở giúp đóng gói các thư mục chứa file `.apk` thành GitHub Releases, cài đặt nhanh qua Termux và quản lý (cài đặt, cập nhật, xóa dữ liệu, gỡ bỏ) nhiều slot package thông qua giao diện Web nội bộ.

## Cấu trúc dự án

- `pack_releases.ps1`: Script Windows PowerShell đóng gói từng thư mục con thành `<branch>.zip` (kèm `manifest.json`), sinh `branches.data` và `checksums.sha256`.
- `installer.sh`: Script cài đặt trên Termux (tải các file từ repo GitHub của bạn vào `~/apk-fleet-manager` và tạo `start.sh`, `stop.sh`).
- `server.py`: Backend Python thuần thư viện chuẩn (không cần `pip`), cung cấp Web UI và API `/api/status`, `/api/clones`, `/api/branches`, `/api/action`. Tự bật chế độ `dry_run` nếu chạy thử trên PC.
- `openUI.html`: Giao diện web quản lý các slot và chuyển nhánh release.
- `config.json`: Cấu hình repo GitHub, tag release và danh sách slot/package.
- `branches.data`: Danh sách nhánh hiển thị trên Web UI (`branch_id=Tên hiển thị`).

---

## Bước 1: Đóng gói các thư mục APK trên Windows

Chuẩn bị một thư mục cha chứa nhiều thư mục con (mỗi thư mục con = 1 nhánh, bên trong chứa các file `.apk`):

```powershell
cd "C:\Users\Phi PC\.gemini\antigravity\scratch\apk-fleet-manager"
powershell -ExecutionPolicy Bypass -File .\pack_releases.ps1 -SourceDir "D:\DuongDan\ThuMucCha" -OutDir ".\dist"
```

Sau khi chạy xong, thư mục `.\dist` sẽ có:
- Các file `<branch>.zip` (mỗi file gồm các `.apk` + `manifest.json`)
- `checksums.sha256`
- `branches.data`

---

## Bước 2: Cấu hình `config.json`

Mở `config.json` và điền thông tin repo GitHub cùng danh sách package bạn muốn quản lý:

```json
{
  "github_repo": "ppcyt-2k/apk-fleet-manager",
  "release_tag": "base-release",
  "host": "127.0.0.1",
  "port": 8080,
  "use_su": true,
  "verify_sha256": true,
  "slots": [
    { "id": 1, "pkg": "com.example.app1" },
    { "id": 2, "pkg": "com.example.app2" }
  ]
}
```

---

## Bước 3: Đẩy lên GitHub

1. Chép `dist\branches.data` đè lên `branches.data` ở thư mục gốc của repo.
2. Đẩy các file sau lên nhánh `main` của repo GitHub:
   - `installer.sh`
   - `server.py`
   - `openUI.html`
   - `config.json`
   - `branches.data`
3. Tạo một Release trên GitHub với tag `base-release` (khớp `release_tag` trong `config.json`) và upload toàn bộ `dist\*.zip` cùng `dist\checksums.sha256` vào Release đó.

---

## Bước 4: Cài đặt & chạy trên Termux (Android)

Trong Termux, chạy lệnh cài đặt:

```bash
curl -fsSL https://raw.githubusercontent.com/ppcyt-2k/apk-fleet-manager/main/installer.sh | bash -s -- ppcyt-2k/apk-fleet-manager
```

Khởi chạy Web UI:

```bash
~/apk-fleet-manager/start.sh
# Hoặc chạy nền (ghi log vào ~/apk-fleet-manager/server.log):
~/apk-fleet-manager/start.sh --bg
# Dừng khi chạy nền:
~/apk-fleet-manager/stop.sh
```

Mở trình duyệt trên điện thoại và truy cập: `http://127.0.0.1:8080`
