# Runbook production: khi có sự cố

Viết ngày 2026-12-29. Chi tiết và lịch sử nằm ở `DEPLOY-VPSDIME.md`, gọi tắt là **DEPLOY**.

- **Chưa lệnh nào trong file này được chạy trên VPS.** Dòng `# chưa chạy thử` nhắc lại điều đó; riêng mục 5 đã thử trên máy Mac. Đọc kết quả của từng khối rồi mới sang khối sau.
- **Chưa có gì của `ops/` được cài lên VPS** (DEPLOY §15.4). Mỗi mục viết cách làm hôm nay trước, phần "Sau khi cài `ops/`" để sau.
- Production còn chạy bản cũ: Celery là `worker` và `beat`. Từ lần deploy production tới là `worker` và `worker-io`. Staging đã là `worker-io`. Lệnh nào khác nhau giữa hai bản thì có ghi.

## 0. Chuẩn bị: làm trước mọi mục

Khối nào ghi `# Mac` thì chạy trên Mac, còn lại trên VPS. Dán từng khối một. Terminal của Mac dùng zsh: gõ `setopt interactivecomments` một lần mỗi cửa sổ, để dòng `#` không thành lệnh.

```bash
# Mac
ssh -i ~/.ssh/id_ed25519_vpsdime deploy@104.237.11.190
```

```bash
# VPS, user deploy. Dán lại khối này mỗi khi mở phiên SSH mới.
cd /srv/sparktal/sparktal-be        # web: cd /srv/sparktal/sparktal-fe
dcp() { local f="-f compose.prod.yaml"; [ ! -f compose.vps.yaml ] || f="$f -f compose.vps.yaml"; docker compose --env-file .env.production $f "$@"; }
dcp ps -a
```

Mọi thứ ổn khi `postgres`, `redis`, `api` (và `web` ở thư mục web) là `healthy`, `migrate` là `Exited (0)`, `worker` và `beat` là `Up`. Ở bản mới, `worker` và `worker-io` cũng phải `healthy`.

Trên VPS **không** gõ `docker compose` trần (nó đọc `compose.yaml` của máy dev), **không** thêm `-v` hay `--volumes` (xoá database), **không** build.

## 1. Cảnh báo nào nghĩa là gì

**Hôm nay không có cảnh báo tự động nào khi web sập hay sao lưu hỏng.** Tự xem bằng mục 2 và ba lệnh này:

```bash
# VPS, user deploy · chưa chạy thử
sudo tail -n 5 /var/log/sparktal-backup.log           # sao lưu chạy Chủ nhật 03:17 UTC; xem ngay dưới khối này
sudo tail -n 1 /var/log/update-cloudflare-ips.log     # đúng: "unchanged (" hoặc "updated (", không quá 8 ngày
df -h / && free -m
```

Script sao lưu đang nằm trên VPS viết gì vào log thì chưa ai ghi lại, nên đừng tìm một câu cố định. Dù nó in gì, cần thấy hai điều: các dòng cuối là của Chủ nhật gần nhất (log không ghi ngày thì xem giờ sửa tệp: `sudo ls -l /var/log/sparktal-backup.log`), và không có dòng nào báo lỗi (`error`, `failed`, `denied`, `No space left`). Chắc chắn hơn thì xem tệp có thật trên R2 và kích thước của nó: khối `rclone lsl` ở mục 5, bước 2. Sau khi cài `backup-script`, lần chạy tốt kết thúc bằng dòng `backup ok`.

`scripts/deploy.sh` của backend in `WARNING Cloudflare IP refresher` khi dòng thứ hai sai: chạy `sudo /usr/local/bin/update-cloudflare-ips` rồi đọc lỗi.

**Sau khi cài `ops/`:**

| Cảnh báo | Nghĩa | Xem ở đâu |
| :--- | :--- | :--- |
| HTTP `app` hoặc `api` | Người dùng không vào được. `/api/v1/health/ready` trả 503 và ghi `database` hay `redis` là `failed` | mục 2 |
| Watchdog | Container hỏng, đĩa trên 80%, RAM còn dưới 400 MB, hoặc cả máy đã chết | `sudo tail /var/log/sparktal-watchdog.log`, rồi mục 2, 3, 4 |
| Sao lưu | Đêm qua không có bản sao lưu tốt. Nghĩa của mã thoát: `ops/README.md`, "Backup exit codes" | `sudo tail /var/log/sparktal-backup.log` |
| Thử khôi phục | Bản sao lưu mới nhất không khôi phục được, hoặc lượt thử hằng tháng không chạy | `sudo tail /var/log/sparktal-restore.log` |
| Danh sách IP Cloudflare | Danh sách không được làm mới | lệnh `update-cloudflare-ips` ở trên |

## 2. Web hoặc máy không phản hồi

**Dấu hiệu:** trang trắng, lỗi 5xx, Cloudflare báo 521/522, SSH không vào được.

```bash
# Mac · chưa chạy thử. Đúng: cả hai dòng 200
for u in https://app.sparktal.com/en/sign-in https://api.sparktal.com/api/v1/health; do curl -s -o /dev/null -m 15 -w "%{http_code} $u\n" "$u"; done
```

```bash
# VPS, user deploy, sau mục 0 · chưa chạy thử
systemctl status docker caddy --no-pager | grep -E '●|Active'
(cd /srv/sparktal/sparktal-be && dcp ps -a); (cd /srv/sparktal/sparktal-fe && dcp ps -a)
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: api.sparktal.com' http://127.0.0.1:8000/api/v1/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/en/sign-in
```

- **SSH không vào được:** mở panel VPSDime, xem máy có chạy không, khởi động lại từ panel. Container tự bật lại, trừ cái đã bị dừng bằng tay.
- **`docker` không active:** `sudo systemctl start docker`; lỗi thì `sudo journalctl -u docker -n 50 --no-pager`.
- **`caddy` không active:** `sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile && sudo systemctl start caddy`.
- **Container dừng hoặc `unhealthy`:** đọc `dcp logs --tail=100 <service>` trước. Hết RAM: mục 3. Đầy đĩa: mục 4. Vừa deploy: mục 6. Không phải ba thứ đó: `dcp up -d --no-build` để bật cái đã dừng, `dcp restart <service>` cho cái `unhealthy`. Đừng `up` khi đang có deploy dở, vì `up` chạy cả migration.
- **`postgres` không lên:** đừng xoá volume `sparktal-prod_pgdata`, đó là toàn bộ dữ liệu. Làm nhánh "Postgres không khởi động" ở cuối mục 5.
- **Hai lệnh `curl` ra 200 mà bên ngoài vẫn lỗi:** `sudo journalctl -u caddy -n 50 --no-pager`, danh sách IP ở mục 1, và <https://www.cloudflarestatus.com>.

**Không bao giờ chuyển `app`/`api` sang mây xám**: origin chỉ nhận Cloudflare, làm vậy là sập hẳn (DEPLOY §13.5).

**Đã ổn khi:** hai địa chỉ ở lệnh đầu ra 200 và đăng nhập được. Từ lần deploy production tới, xem thêm `https://api.sparktal.com/api/v1/health/ready` (200 khi cả database và Redis trả lời): `/health` chỉ cho biết tiến trình API còn sống. Hôm nay `ready` ra 404 trên production.

## 3. Hết RAM

**Dấu hiệu:** container tự khởi động lại, `OOMKilled=true`, RAM trống gần 0. Máy có 4 GB và không có swap.

```bash
# VPS, user deploy · chưa chạy thử
free -m; docker stats --no-stream
docker inspect -f '{{.Name}} OOMKilled={{.State.OOMKilled}} restart={{.RestartCount}} {{.State.Status}}' $(docker ps -aq)
```

`restart` lớn dần cũng đáng ngờ, kể cả khi `OOMKilled=false`: cờ này chỉ nói về lần chạy gần nhất.

1. Tắt staging trước, dữ liệu staging vẫn giữ. Trên Mac (chưa chạy thử): `cd ~/sparktal/sparktal-be && scripts/staging.sh stop`
2. Vẫn thiếu thì khởi động lại đúng service đang phình, trên VPS: `dcp restart worker`
3. Chỉ một container cứ chạm trần của nó, trong khi máy còn RAM, thì nâng trần:

```bash
# VPS, user deploy, sau mục 0 · chưa chạy thử
cp -p .env.production ".env.production.bak-$(date +%F-%H%M)"
```

Sửa bằng `nano .env.production` (gõ tay, đừng dán chung với lệnh khác): sửa hoặc thêm dòng `WORKER_MEM_LIMIT=1100m`. Lưu xong mới chạy:

```bash
# VPS, user deploy, sau mục 0 · chưa chạy thử
dcp up -d --no-build --no-deps worker      # tạo lại đúng service đó, việc đang chạy dở bị ngắt
docker inspect -f '{{.HostConfig.Memory}}' $(dcp ps -q worker)     # tính bằng byte
```

Các biến: `API_MEM_LIMIT`, `WORKER_MEM_LIMIT`, `POSTGRES_MEM_LIMIT`, `REDIS_MEM_LIMIT`; bản cũ có `BEAT_MEM_LIMIT`, bản mới thay bằng `IO_WORKER_MEM_LIMIT`; web là `WEB_MEM_LIMIT` ở thư mục web. `mem_limit` trong `compose.vps.yaml` thắng biến: số ở dòng cuối không đổi thì xem file đó.

**Đã ổn khi:** `free -m` còn trên 400 MB `available` và `restart` không tăng sau 15 phút.

## 4. Đầy ổ đĩa

**Dấu hiệu:** `df -h /` trên 80%, deploy báo `only … MB free`, Postgres báo `No space left on device`.

```bash
# VPS, user deploy · chưa chạy thử
df -h /; docker system df
sudo sh -c 'du -h /var/lib/docker/containers/*/*-json.log | sort -h | tail -n 5'
sudo du -xh --max-depth=2 /var /srv /home /root | sort -h | tail -n 15
```

```bash
# VPS, user deploy · chưa chạy thử. XOÁ image không còn tên và cache build. Không đụng dữ liệu.
docker image prune -f && docker builder prune -af
```

Không dùng `docker image prune -af`: nó xoá cả image `:previous`, là đường rollback. Không bao giờ thêm `--volumes`.

Production hôm nay **chưa giới hạn log của container**; giới hạn 3 file × 10 MB có từ lần deploy tới. Nếu log là thứ lớn nhất:

```bash
# VPS, user deploy · chưa chạy thử. XOÁ HẾT log cũ của mọi container, không lấy lại được.
sudo sh -c 'truncate -s 0 /var/lib/docker/containers/*/*-json.log'
```

**Đã ổn khi:** `df -h /` còn ít nhất 3 GB trống (dưới mức đó script deploy từ chối chạy) và `dcp ps -a` như mục 0. Postgres đã dừng vì đầy đĩa thì chạy `dcp up -d --no-build`.

## 5. Khôi phục dữ liệu

**Dấu hiệu:** dữ liệu bị xoá hoặc hỏng, hoặc Postgres không khởi động được. Mọi thứ ghi sau lúc sao lưu **sẽ không có** trong bản khôi phục. Chỉ thiếu vài dòng thì đừng thay cả database: dừng ở bước 2 và hỏi người biết SQL.

Không bước nào xoá database hiện tại: nó chỉ đổi tên, nên quay lại được. Tắt cảnh báo trước nếu đã cài (mục 9). Bước 1 đến 6 và "Quay lại" đã thử trên Postgres 18 ở máy Mac với dữ liệu giả, chưa thử trên VPS.

- Postgres chạy: đi từ bước 1.
- Postgres không chạy: dán khối bước 1 (`user=` và `db=` sẽ trống), rồi làm nhánh "Postgres không khởi động" ở cuối mục này.
- Mất phiên SSH giữa chừng: `sudo -i`, dán lại khối bước 1, rồi chạy khối "Chỉ xem" ở bước 4 để biết đang ở đâu.

### Bước 1. Mở phiên root và đặt biến

```bash
# VPS, user deploy
sudo -i
```

```bash
# VPS, root. Không thay đổi gì, dán lại bao nhiêu lần cũng được.
cd /srv/sparktal/sparktal-be; umask 077
dcp() ( cd /srv/sparktal/sparktal-be || exit; f="-f compose.prod.yaml"; [ ! -f compose.vps.yaml ] || f="$f -f compose.vps.yaml"; docker compose --env-file .env.production $f "$@"; )
stopall() { local r; dcp stop "$@" && r=$(dcp ps -q "$@") && [ -z "$r" ] || { echo "CHƯA DỪNG ĐƯỢC $*: KHÔNG LÀM TIẾP"; return 1; }; }
volfree() { local r; docker volume inspect sparktal-prod_pgdata > /dev/null && r=$(docker ps -q --filter volume=sparktal-prod_pgdata) && [ -z "$r" ] || { echo "CÒN CONTAINER DÙNG THƯ MỤC DỮ LIỆU: KHÔNG LÀM TIẾP"; return 1; }; }
dbempty() { [ -n "$D" ] && [ "$(dcp exec -T postgres psql -XAt -U "$U" -d "$D" -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'" < /dev/null)" = 0 ] || { echo "DATABASE '$D' KHÔNG TRỐNG HOẶC KHÔNG CÓ: CHƯA NẠP GÌ"; return 1; }; }
sql() { dcp exec -T postgres psql -X -v ON_ERROR_STOP=1 -U "$U" -d postgres "$@" < /dev/null; }
U=$(dcp exec -T postgres printenv POSTGRES_USER < /dev/null); D=$(dcp exec -T postgres printenv POSTGRES_DB < /dev/null)
stamp=$(date +%Y%m%d_%H%M%S); broken="${D}_broken_$stamp"
apps=$(dcp config --services | grep -vxE 'postgres|redis|migrate' | tr '\n' ' ')
echo "user=$U db=$D giữ lại=$broken dừng=$apps"; df -h /
```

Đúng khi không chỗ nào trống, `dừng=` có `api`, `worker` và `beat` (bản mới: `worker-io`), và đĩa còn chỗ. Khối này cũng đặt ba lệnh kiểm tra mà các bước sau cần: đã dừng thật chưa, thư mục dữ liệu còn ai dùng không, database có trống không. Báo `chưa làm bước 1` hoặc `command not found` ở bước sau nghĩa là phải dán lại khối này. `db=` là tên database thật; các ví dụ dưới đây viết `sparktal`.

**Đừng để sao lưu chạy trùng.** `pgrep -af 'sparktal-(backup|restore)'` không được ra gì. Đừng bắt đầu trong khoảng 02:00 đến 03:00 sáng giờ VN khi đã cài lịch sao lưu hằng đêm (hôm nay: 10:00 đến 11:00 sáng Chủ nhật). Sao lưu chạy giữa lúc nạp sẽ chép một database mới nạp một nửa mà vẫn báo thành công. Vì vậy, sau khi khôi phục, coi bản sao lưu của đêm đó là đáng ngờ và đừng dùng nó để khôi phục.

### Bước 2. Lấy tệp sao lưu. Chọn A hoặc B

**A. Hôm nay.** Có hai nguồn, chọn tệp mới nhất mà vẫn có trước lúc hỏng:

- `ls -lh /home/deploy/backups/`: tệp `pre-deploy-*.sql.gz` do script deploy tạo khi có migration, và các bản dump tay.
- Bản sao lưu hằng tuần trên R2, chạy Chủ nhật 03:17 UTC, giữ 4 bản. Có thể cũ tới 7 ngày.

```bash
# VPS, root, sau bước 1 · chưa chạy thử. Khoá R2 lấy từ .env.production, không in ra.
v() { sed -n "s/^$1=//p" .env.production | tail -n 1 | tr -d '\r' | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"; }
export RCLONE_CONFIG=/dev/null RCLONE_CONFIG_R2_TYPE=s3 RCLONE_CONFIG_R2_PROVIDER=Cloudflare RCLONE_CONFIG_R2_REGION=auto RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
export RCLONE_CONFIG_R2_ENDPOINT="$(v AWS_S3_ENDPOINT_URL)" RCLONE_CONFIG_R2_ACCESS_KEY_ID="$(v AWS_ACCESS_KEY_ID)" RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$(v AWS_SECRET_ACCESS_KEY)"
rclone lsl "R2:$(v AWS_STORAGE_BUCKET_NAME)/backups/"
```

```bash
# VPS, root · chưa chạy thử. Thay ngày bằng ngày có trong danh sách. Tải lỗi thì f để trống, các bước sau sẽ từ chối.
f=/root/restore-${stamp:?chưa làm bước 1}.sql.gz \
  && rclone copyto "R2:$(v AWS_STORAGE_BUCKET_NAME)/backups/sparktal-2026-12-27.sql.gz" "$f" || f=
```

Dùng tệp có sẵn trên máy thì chỉ cần `f=/home/deploy/backups/<tên>.sql.gz`. Kiểm tra tệp:

```bash
# VPS, root
ls -lh "$f"; gzip -t "$f" && gzip -dc "$f" | tail -n 20 | grep -c '^-- PostgreSQL database dump complete'
```

`1` là tệp đủ. **`0` hoặc báo lỗi là tệp bị cụt: chọn tệp khác**, dù tệp trông có vẻ bình thường.

**B. Sau khi cài `ops/`.** Xem danh sách bằng `sparktal-restore.sh list`. Nó in đường dẫn bắt đầu bằng `daily/`, `monthly/` hoặc `legacy/`; khi `fetch` phải thêm `db/` ở trước.

```bash
# VPS, root, sau bước 1 · chưa chạy thử. Thay tên tệp bằng tên trong danh sách.
f=/root/restore-${stamp:?chưa làm bước 1}.dump \
  && sparktal-restore.sh fetch db/daily/sparktal-20261230T191704Z.dump "$f" && ls -lh "$f" || f=
```

Muốn tải thêm một tệp nữa trong cùng phiên thì **dán lại khối bước 1 trước**: `fetch` không ghi đè tệp đã có cùng giờ, nên lần thứ hai sẽ bị từ chối và `f` thành trống.

Tệp dưới `db/legacy/` là SQL nén như phần A: tải về với đuôi `.sql.gz` thay cho `.dump`, kiểm tra như phần A và dùng lệnh A ở bước 5.

### Bước 3. Dừng app và cất một bản dump của database hiện tại

```bash
# VPS, root. Từ đây người dùng không vào được.
stopall ${apps:?chưa làm bước 1} \
  && dcp exec -T postgres pg_dump -U "$U" -d "$D" -Fc < /dev/null > "/root/truoc-khoi-phuc-$(date +%Y%m%d_%H%M%S).dump"; ls -lh /root/truoc-khoi-phuc-*
```

Thấy `CHƯA DỪNG ĐƯỢC` thì đừng sang bước 4: chạy lại, vẫn vậy thì `sudo systemctl status docker`. Lệnh dump lỗi vì database đã hỏng thì vẫn đi tiếp được: database cũ còn nguyên sau bước 4.

### Bước 4. Đổi tên database hiện tại, tạo database trống

```bash
# VPS, root. KHÔNG xoá gì: database hiện tại đổi tên thành $broken.
stopall ${apps:?chưa làm bước 1} \
  && sql -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${D:?bước 1 chưa có tên database}'" \
  && sql -c "ALTER DATABASE \"$D\" RENAME TO \"$broken\"" \
  && sql -c "CREATE DATABASE \"$D\" OWNER \"$U\"" && echo XONG
```

Thấy `XONG` thì sang bước 5. Không thấy thì **đừng sang bước 5**, xem đang ở đâu:

```bash
# VPS, root. Chỉ xem.
sql -Atc "SELECT datname FROM pg_database WHERE datname NOT LIKE 'template%' ORDER BY 1"
```

- **Có `sparktal`, không có `sparktal_broken_…` của lần này:** chưa đổi gì. Lỗi là `is being accessed by other users` thì chạy lại cả khối bước 4. Lỗi khác thì `dcp up -d --no-build` để mở lại web như trước, rồi tìm nguyên nhân.
- **Có `sparktal_broken_…`, không có `sparktal`:** đã đổi tên, chưa tạo database mới. **Đừng chạy lại cả khối.** Nếu vừa mở phiên mới, đặt `broken=` bằng đúng tên trong danh sách trước. Rồi chạy một trong hai khối dưới: đi tiếp nếu lỗi là `is being accessed by other users`; mọi lỗi khác (đầy đĩa, `No space left`…) thì quay về, sửa nguyên nhân, rồi làm lại từ bước 1. Đi tiếp mà vẫn lỗi thì quay về.
- **Có cả hai:** bước 4 đã xong. Chưa nạp gì thì sang bước 5; đã nạp dở thì "Quay lại".

```bash
# VPS, root. ĐI TIẾP: tạo database trống. Ra CREATE DATABASE thì sang bước 5.
stopall ${apps:?chưa làm bước 1} && sql -c "CREATE DATABASE \"$D\" OWNER \"$U\""
```

```bash
# VPS, root. QUAY VỀ: trả lại tên cũ và mở lại web như trước.
sql -c "ALTER DATABASE \"$broken\" RENAME TO \"$D\"" && dcp up -d --no-build
```

### Bước 5. Nạp bản sao lưu. Chạy đúng một trong hai lệnh

```bash
# VPS, root. A: tệp .sql.gz. Tệp bị cụt, hoặc database không trống, thì khối này không nạp gì.
if ! dbempty; then echo "bước 4 chưa xong, hoặc đã nạp rồi"
elif gzip -t "$f" && gzip -dc "$f" | tail -n 20 | grep -q '^-- PostgreSQL database dump complete'; then
  gunzip -c "$f" | dcp exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$U" -d "$D" > /dev/null; echo "mã thoát: ${PIPESTATUS[*]}"
else echo "TỆP BỊ CỤT, CHƯA NẠP GÌ: chọn tệp khác ở bước 2 rồi chạy lại khối này"; fi
```

```bash
# VPS, root. B: tệp .dump. Database không trống thì không nạp gì.
dbempty && dcp exec -T postgres pg_restore -U "$U" -d "$D" --no-owner --no-acl --exit-on-error < "$f"; echo "mã thoát: $?"
```

Cần thấy `mã thoát: 0 0` (B: `mã thoát: 0`) **và** không có dòng `ERROR`. Như vậy mới là nạp hết tệp; dữ liệu đúng hay không thì xem số dòng ở bước 6. Lỗi giữa chừng: chưa mất gì, làm "Quay lại". Muốn thử tệp khác sau đó thì làm lại từ bước 1. (Đang ở nhánh "Postgres không khởi động" thì không có gì để quay lại: dán lại khối bước 1, chọn tệp ở bước 2, rồi làm bước 4 và 5. Bước 4 cất database nạp dở sang tên khác.)

### Bước 6. Bật lại và kiểm tra

Chỉ làm khi bước 5 đã đạt. Đang quay về bản code cũ (mục 6) thì **bỏ dòng `up`** và chạy rollback trên Mac: `up` với code mới sẽ chạy lại migration.

```bash
# VPS, root. up cũng chạy các migration mà bản sao lưu chưa có.
dcp up -d --no-build; sleep 60; dcp ps -a
```

```bash
# VPS, root. Số dòng của database cũ, rồi của bản khôi phục
for db in "$broken" "$D"; do echo "== $db"; dcp exec -T postgres psql -X -U "$U" -d "$db" -c "SELECT (SELECT count(*) FROM accounts_user) AS users, (SELECT count(*) FROM jobs_job) AS jobs, (SELECT count(*) FROM candidates_application) AS applications, (SELECT count(*) FROM chat_message) AS messages" < /dev/null; done
```

**Đã ổn khi:** các container như mục 0, số dòng của bản khôi phục hợp lý so với database cũ (không cột nào bỗng về 0), đăng nhập được và mở được một vị trí.

### Quay lại database trước khi khôi phục

Dùng được cả ở phiên mới, sau khi dán lại khối bước 1. Lấy tên từ danh sách của máy chủ, đừng đoán:

```bash
# VPS, root. Chỉ xem.
sql -Atc "SELECT datname FROM pg_database WHERE datname LIKE '%\_broken\_%' ORDER BY 1"
```

```bash
# VPS, root. THAY tên ở dòng đầu bằng tên trong danh sách. Chỉ đổi tên, không xoá.
broken=sparktal_broken_20261230_021500
has() { [ "$(sql -Atc "SELECT count(*) FROM pg_database WHERE datname = '$1'")" = 1 ]; }
if ! { [[ -n "$D" && "$broken" == "${D}_broken_"* ]] && has "$broken"; }; then echo "KHÔNG CÓ DATABASE $broken, CHƯA ĐỔI GÌ: xem lại danh sách"
elif stopall ${apps:?chưa làm bước 1}; then
  sql -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$D', '$broken')"
  { ! has "$D" || sql -c "ALTER DATABASE \"$D\" RENAME TO \"${D}_restored_$(date +%Y%m%d_%H%M%S)\""; } \
    && sql -c "ALTER DATABASE \"$broken\" RENAME TO \"$D\"" && dcp up -d --no-build && echo XONG
fi
```

Có nhiều tên thì chọn tên có giờ sớm nhất **của sự cố này**: đó là database gốc. Không thấy `XONG` thì chạy lại cả khối; nó tự làm tiếp phần còn thiếu.

### Dọn dẹp, vài ngày sau

```bash
# VPS, root, sau bước 1. Chỉ xem: các database cũ, và bản còn lại sau khi "Quay lại"
sql -Atc "SELECT datname FROM pg_database WHERE datname LIKE '%\_broken\_%' OR datname LIKE '%\_restored\_%' ORDER BY 1"
```

```bash
# VPS, root. XOÁ HẲN, không lấy lại được. Chạy một lần cho mỗi tên trong danh sách. Tên khác hai dạng này bị từ chối.
x=sparktal_broken_20261230_021500
[[ "$x" == *_broken_2* || "$x" == *_restored_2* ]] && sql -c "DROP DATABASE \"$x\""
```

```bash
# VPS, root. XOÁ HẲN các tệp sao lưu đã tải về và bản dump ở bước 3; hỏi từng tệp.
rm -i /root/restore-* /root/truoc-khoi-phuc-*
```

### Nhánh: Postgres không khởi động

Thử bật riêng nó trước, sau khối bước 1:

```bash
# VPS, root · chưa chạy thử trên VPS
dcp up -d --no-build --no-deps postgres; sleep 30; dcp ps -a postgres; dcp logs --tail=40 postgres
```

- `healthy`: dán lại khối bước 1. Dữ liệu còn tốt thì chỉ cần `dcp up -d --no-build`.
- Log nói `No space left on device`: mục 4. Container bị giết vì hết RAM: mục 3. **Hai trường hợp này dữ liệu không hỏng, đừng làm tiếp nhánh này.**
- Log nói `automatic recovery in progress` hoặc `the database system is starting up`: Postgres đang tự sửa, đợi vài phút rồi chạy lại khối trên. Vẫn vậy mà log không nhích: xem "Postgres còn trả lời" dưới khối tiếp theo.
- Log nói dữ liệu hỏng (`PANIC`, `could not locate a valid checkpoint record`, `invalid page`, `could not open file`, `could not find the database system`…) và lần bật nào cũng vậy: làm khối dưới. Đừng chạy `pg_resetwal`.

Dữ liệu nằm trong volume `sparktal-prod_pgdata`, thư mục `18`. Khối này **không xoá và không chép gì**: nó chuyển thư mục đó sang tên khác trong cùng volume, để Postgres tự tạo một thư mục trống.

```bash
# VPS, root, sau bước 1 · đã thử với một project compose giả trên Mac, chưa chạy thử trên VPS. Dán lại lần nữa cũng không sao.
if dcp exec -T postgres pg_isready < /dev/null | grep -E 'accepting|rejecting'; then echo "POSTGRES CÒN TRẢ LỜI, KHÔNG CHUYỂN GÌ. accepting: thử bước 1 đến 6 trước. rejecting: đợi vài phút, xem log. Không được nữa, và chưa lần nào thấy dòng thư mục cũ, thì: dcp stop postgres, rồi dán lại khối này"
elif old=hong-${stamp:?chưa làm bước 1} && stopall ${apps:?chưa làm bước 1} postgres && volfree; then
  dcp run --rm --no-deps -T --entrypoint sh postgres -c "cd /var/lib/postgresql && if test -d $old/18; then echo 'đã chuyển từ lần trước'; elif test -d 18; then mkdir -p $old && mv 18 $old/; else ls -l .; echo 'KHÔNG CÒN THƯ MỤC 18, có lẽ đã chuyển ở phiên trước: chạy khối dcp up ở đầu nhánh này'; false; fi && ls -l . $old" < /dev/null \
    && dcp up -d --no-build --no-deps postgres && sleep 30 && dcp ps -a postgres && echo "thư mục cũ: $old"
fi
```

- **Postgres còn trả lời** (`POSTGRES CÒN TRẢ LỜI`). `accepting connections`: thử bước 1 đến 6 trước, vì chúng không cần chuyển thư mục. Các bước đó cũng lỗi, hoặc vẫn `rejecting` sau vài phút mà log không nhích: chạy `dcp stop postgres` rồi dán lại khối trên, lần này nó làm tiếp. Đã thấy dòng `thư mục cũ` rồi thì đừng làm vậy: Postgres đang chạy là bản mới.
- `postgres` là `healthy` và thư mục `18` nằm trong `hong-…`: dán lại khối bước 1 (giờ `user=` và `db=` có giá trị), làm bước 2, **bỏ bước 3 và 4** vì database mới đang trống, rồi bước 5 và 6. Ở bước 6, lỗi `database "…_broken_…" does not exist` là bình thường.
- Chưa `healthy`: đợi thêm một phút rồi `dcp ps -a postgres; dcp logs --tail=40 postgres`. Đầy đĩa hoặc hết RAM thì làm mục 4, mục 3, rồi dán lại khối trên. Lỗi khác thì lỗi không nằm ở dữ liệu cũ (thư mục mới đang trống): xem `compose.vps.yaml` và `.env.production` vừa bị sửa gì, trả lại rồi dán lại khối trên.
- Dừng giữa chừng, không có dòng `thư mục cũ`: chưa mất gì. Đọc lỗi rồi dán lại khối trên. Báo `KHÔNG CÒN THƯ MỤC 18` (thường là mất phiên giữa chừng): chạy khối `dcp up … postgres` ở đầu nhánh, Postgres tạo thư mục trống, rồi làm tiếp như dòng `healthy` ở trên.
- Có nhiều thư mục `hong-…`: đã chuyển hơn một lần. **Thư mục có giờ sớm nhất của sự cố này, mà bên trong còn `18`, giữ dữ liệu thật**; các thư mục sau là bản mới tạo.

Muốn trả thư mục cũ về chỗ cũ, ví dụ để người biết Postgres cứu dữ liệu:

```bash
# VPS, root, sau bước 1 · đã thử như trên. THAY tên hong-… ở dòng đầu bằng tên thật. Không xoá gì. Xong thì Postgres đang dừng.
old=hong-20261230_021500
if ! { [[ "$old" == hong-2* ]] && dcp run --rm --no-deps -T --entrypoint sh postgres -c "cd /var/lib/postgresql && ls && test -d $old/18" < /dev/null; }; then echo "KHÔNG CÓ $old/18, CHƯA ĐỔI GÌ: xem lại danh sách"
elif new=moi-${stamp:?chưa làm bước 1} && stopall ${apps:?chưa làm bước 1} postgres && volfree; then
  dcp run --rm --no-deps -T --entrypoint sh postgres -c "cd /var/lib/postgresql && { test ! -d 18 || { mkdir -p $new && test ! -e $new/18 && mv 18 $new/; }; } && mv $old/18 18 && ls" < /dev/null && echo XONG
fi
```

Muốn chạy lại trên thư mục đó thì `dcp up -d --no-build`. Thư mục `hong-…` có dữ liệu cá nhân và chiếm chỗ: khi không cần cứu nữa thì nhờ người biết Postgres xoá.

### Tệp đã tải lên (CV, tệp chat, ảnh công ty)

**Hôm nay các tệp này không có bản sao nào.** Đã mất trong bucket `sparktal-prod` là mất hẳn, và khôi phục database không đem chúng về. Sau khi cài `ops/`: `sparktal-restore.sh restore-objects`, cách làm ở `ops/README.md`, phần "Restoring uploads".

## 6. Rollback sau khi deploy

**Dấu hiệu:** bản mới lỗi. Đọc dòng `deploy:` cuối cùng trước:

- **Mất cửa sổ, không rõ đã tới đâu, hoặc lệnh báo `no such service: beat`:** đừng đoán và chưa bật gì cả. DEPLOY §11, "Mất cửa sổ, hoặc không rõ đã tới đâu", có một khối chỉ xem và bảng cho biết phải làm gì.
- `rolled back; … is not live`: script đã tự quay về, thường không phải làm gì thêm. Lần deploy production tới thì khác, vì migration có thể đã chạy: xem bảng "Khi bước 9 hoặc 10 không xong" ở DEPLOY §11.
- `the running containers are untouched` (web: `the running container is untouched`) hoặc `the checks failed`: bản cũ không bị đụng tới. Sửa lỗi rồi deploy lại. Đã dừng `api` bằng tay trước lần deploy backend này (DEPLOY §11), và chưa lần chạy nào trong lượt đó tới bước `up`, thì bật lại ngay, trước khi tìm lỗi: `docker start sparktal-prod-api-1 sparktal-prod-worker-1 sparktal-prod-beat-1` (bản mới: `sparktal-prod-worker-io-1` thay cho `beat`). Gọi theo tên container, đừng dùng `dcp start`: checkout trên VPS có thể đã ở bản mới, không có `beat`. Đã có migration mới chạy, hoặc container `api` hay `worker-io` mới đã được tạo, thì **không bao giờ** bật lại container cũ.
- `nothing was rolled back`: **đừng** rollback ngay, làm theo DEPLOY §11, "Bước 9: `swap failed`".
- `lost the connection to the VPS during the swap`: chưa biết kết quả, làm theo DEPLOY §10 (lần deploy production tới: như dòng "Mất cửa sổ" ở trên).

**Khi nào rollback một mình là sai.** Migration không tự lùi. Lần deploy production tới có `jobs/0015` và `companies/0006` xoá cột, và `candidates/0011` thêm cột mà code cũ không điền. Sau lần đó, chỉ đưa code cũ về thì mọi truy vấn vị trí và công ty đều lỗi. Chọn một:

1. **Chưa mở lại cho người dùng, hoặc chấp nhận mất dữ liệu ghi từ lúc deploy:** làm mục 5 với tệp `pre-deploy-*.sql.gz` của lần đó (đã deploy lại nhiều lần thì lấy tệp của lần đầu), bỏ dòng `up` ở bước 6, rồi rollback. Đây là cách sạch nhất.
2. **Phải giữ dữ liệu mới:** lùi migration bằng tay theo DEPLOY §11 và §11.1, rồi rollback. Báo `No migrations to apply` là đang chạy nhầm image: dừng lại. Cách này lùi luôn `chat/0007` và xoá `hiring_stageaction`. Đọc cái giá ở đó trước.

Cả hai cách, ở lần deploy production tới, đều đi theo R1 đến R6 của "Quay về bản cũ" (DEPLOY §11), kể cả bước chứng minh migration đã lùi (R5) trước khi rollback.

Ngoài trường hợp 2, không bao giờ lùi `chat/0007` bằng tay (`migrate chat 0006`): lần deploy sau sẽ sửa tin nhắn lần thứ hai và làm sai chữ người dùng đã gõ.

```bash
# Mac, script hiện tại của nhánh staging, backend trước rồi web · chưa chạy thử
cd ~/sparktal/sparktal-be && scripts/deploy.sh rollback
```

```bash
# Mac, CHỈ khi backend đã báo rolled back · chưa chạy thử
cd ~/sparktal/sparktal-fe && scripts/deploy.sh rollback
```

- Chỉ rollback bên nào **đã** deploy trong lượt này. Bên chưa deploy sẽ bị lùi thêm một bản.
- Mỗi lần rollback chỉ về được một bản. Hôm nay, theo ghi chép, đó là bản **trước** bản vá bảo mật 2026-12-09.
- Về bản cũ hơn: `scripts/deploy.sh <commit>`, commit phải có trên `origin/main`. Script build lại image và cũng không lùi migration.
- Về bản trước khi có `worker-io`: việc trong hàng đợi mới không ai làm, xem DEPLOY §11, "Quay về bản trước khi tách worker".
- `WARNING web cannot reach the API at API_INTERNAL_URL. The release stays`: lỗi nằm ở API. Sửa theo mục 2, không cần deploy lại web. Còn `web cannot reach the API …, and the web container before this one could` nghĩa là script đã tự quay về: kiểm tra `API_INTERNAL_URL` trong `/srv/sparktal/sparktal-fe/.env.production`.
- Đã cài giám sát: dừng service bằng tay trước khi deploy, rollback hay khôi phục thì **tạm dừng các monitor trước**. Script chỉ báo cho watchdog sau khi build xong, vài phút sau khi bạn dừng, nên trước đó watchdog báo các service bị dừng.
- Rollback về bản chưa có `/api/v1/health/ready` (mọi bản trước lần deploy production tới): đổi monitor HTTP của API về lại `https://api.sparktal.com/api/v1/health`. Bản cũ trả 404 ở địa chỉ `ready`, nên monitor sẽ báo động mãi.
- Tệp `.git/sparktal-deploying` còn sót trên VPS là vô hại (DEPLOY §15.2).

```bash
# VPS, user deploy · chưa chạy thử: bản đang chạy được build từ commit nào
docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' sparktal-be:prod sparktal-fe:prod
```

**Đã ổn khi:** script in `deploy: rolled back to the previous image`, `dcp ps -a` như mục 0, hai địa chỉ ở mục 2 ra 200.

## 7. Dựng VPS mới

**Dấu hiệu:** máy cũ mất hẳn. Hôm nay **Caddyfile, `compose.vps.yaml` và các `.env.production` chỉ có trên VPS**. Làm ngay bốn khối này khi máy còn sống. Mỗi lần được hỏi mật khẩu mới thì cất nó vào trình quản lý mật khẩu **trước** khi mở thử, và khi mở thử thì dán từ đó ra, đừng gõ theo trí nhớ. Xong thì chép cả hai tệp sang một nơi thứ ba:

```bash
# Mac · chưa chạy thử. Chỉ đọc VPS, hỏi một mật khẩu mới để mã hoá.
cd ~/sparktal/sparktal-be && ops/env-escrow.sh
```

```bash
# Mac · chưa chạy thử. Mở thử. THAY tên tệp bằng tên ở dòng "wrote" của khối trên.
age -d ~/sparktal-secrets/sparktal-env-2026-12-29.tar.gz.age | tar -tz
```

Đúng khi số tên tệp in ra bằng số ở dòng `… files are in the archive` của khối đầu, và có đủ bốn `.env.production`. Không mở được thì tệp đó vô dụng: xoá nó và chạy lại khối đầu.

```bash
# Mac, sau khi mở thử được · chưa chạy thử. Cũng hỏi mật khẩu mới.
a=~/sparktal-secrets/caddy-compose-$(date +%F-%H%M%S).tar.gz.age
ssh -n -i ~/.ssh/id_ed25519_vpsdime deploy@104.237.11.190 'sudo tar -C / -cz etc/caddy/Caddyfile srv/sparktal/sparktal-be/compose.vps.yaml srv/sparktal-stg/sparktal-be/compose.vps.yaml' | age -p -o "$a"
```

```bash
# Mac, cùng cửa sổ · chưa chạy thử. Phải ra ba tên tệp, không thì bản này hỏng, làm lại.
age -d "$a" | tar -tz
```

Khi phải dựng máy mới (Ubuntu 24.04, 4 GB), **chưa ai làm thử trọn vẹn**:

```bash
# Mac. Thay bằng địa chỉ mới. MỞ CỬA SỔ MỚI THÌ DÁN LẠI, không thì script deploy vào địa chỉ máy cũ.
IP=203.0.113.10
export DEPLOY_HOST=deploy@$IP
```

```bash
# Mac, cùng cửa sổ. Chỉ in ra các lệnh, chưa đổi gì. Đọc hết.
cd ~/sparktal/sparktal-be && scp -i ~/.ssh/id_ed25519_vpsdime ops/bootstrap.sh "root@${IP:?chưa đặt IP}:/root/" \
  && ssh -n -i ~/.ssh/id_ed25519_vpsdime "root@$IP" 'bash /root/bootstrap.sh --dry-run'
```

```bash
# Mac, cùng cửa sổ. Thay đổi máy mới, rồi in ra 9 bước làm tay
ssh -n -i ~/.ssh/id_ed25519_vpsdime "root@${IP:?chưa đặt IP}" 'bash /root/bootstrap.sh'
```

Làm theo 9 bước mà script in ra, với các khác biệt của hôm nay:

- Bước 5: mở cả hai tệp `.age`. Tệp thứ hai mở làm hai lần như khối dưới, vì Caddyfile cần danh sách IP mà bước 6 mới tạo.
- Bước 7: bỏ qua `cron-backup`, `cron-restore`, `cron-watchdog` khi chưa có khoá và cấu hình của chúng, và `cron-staging-stop` khi chưa quyết định.
- Bước 8: deploy đúng commit mà bản cũ đang chạy (theo ghi chép: BE `dce70f1`, FE `ae57b88`), bằng `DEPLOY_SKIP_CHECKS=1 scripts/deploy.sh <commit>`: bước kiểm tra mới không chạy được trên code cũ đó.
- Bước 9: mục 5, phần A. Bản hằng tuần nằm trên R2 nên còn nguyên khi mất VPS.

```bash
# Mac, cùng terminal, ở bước 5: chỉ compose.vps.yaml · chưa chạy thử trên VPS. Thay ngày trong tên tệp.
a=~/sparktal-secrets/caddy-compose-2026-12-29-101500.tar.gz.age
age -d "$a" | ssh -i ~/.ssh/id_ed25519_vpsdime "${DEPLOY_HOST:?chưa đặt DEPLOY_HOST}" 'sudo tar -xz -C / --exclude=etc/caddy/Caddyfile'
```

```bash
# Mac, cùng terminal, SAU bước 6: Caddyfile · chưa chạy thử trên VPS
age -d "$a" | ssh -i ~/.ssh/id_ed25519_vpsdime "${DEPLOY_HOST:?chưa đặt DEPLOY_HOST}" 'sudo tar -xz -C / etc/caddy/Caddyfile && sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile && sudo systemctl reload caddy'
```

**Đã ổn khi:** kiểm tra của mục 2 và mục 5 đều đạt.

## 8. Bật và tắt staging

```bash
# Mac · chưa chạy thử trên VPS (cú pháp đã thử)
cd ~/sparktal/sparktal-be && scripts/staging.sh status
```

Cùng thư mục đó: `scripts/staging.sh start` bật bản đã deploy lần cuối; `scripts/staging.sh stop` tắt, dữ liệu giữ nguyên, reboot vẫn tắt.

- Hôm nay staging chạy tới khi có người tắt. Dùng xong thì `stop` để trả RAM cho production.
- `scripts/deploy-staging.sh` của mỗi repo tự bật phần của nó. Deploy web cần API staging đang chạy.
- Sau khi cài `cron-staging-stop`: staging tự tắt lúc 02:00 sáng giờ VN, hôm sau phải `start` lại.

**Đã ổn khi:** `status` cho thấy đúng trạng thái và đăng nhập được ở <https://stg-app.sparktal.com>. Mã 401 của trang này không nói lên gì: Caddy hỏi mật khẩu cả khi staging đang tắt.

## 9. Bảo trì có kế hoạch (reboot, khởi động lại Docker)

1. **Tạm dừng các monitor ở dịch vụ giám sát trước**, nếu đã cài. Hôm nay chưa có gì để tắt.
2. Chọn giờ vắng, không trùng sao lưu: hôm nay là 10:17 sáng Chủ nhật giờ VN, sau khi cài là 02:17 mỗi đêm. `pgrep -af sparktal-backup` không được ra gì.
3. Không có deploy đang chạy. Tắt staging (mục 8), nếu không nó cũng tự bật lại.

```bash
# VPS, user deploy · chưa chạy thử. Cả production ngừng vài phút.
sudo reboot
```

4. Đợi 2 đến 3 phút, làm kiểm tra của mục 2. Chỉ bật monitor lại khi đã đạt.
