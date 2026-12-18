# Thử nghiệm cao độ đoạn đường: DEM, HAND và trũng tương đối

Chạy ngày 2026-12-18 trên nhánh `feature/database-data`, với 25158 đoạn trong `segment_station`.

- `dem_m`: cao độ Copernicus GLO-30 (30 m, mốc EGM2008). `hand_m`: HAND Copernicus GLO-30, tức độ cao so với kênh rạch gần nhất, cùng lưới với DEM. Mỗi đoạn lấy giá trị nhỏ nhất của 5 điểm dọc đường, bỏ điểm rơi trên mặt nước (DEM <= 0 m), xem `scripts/load_elevation.py`.
- Rủi ro tính cho mốc 2022-10-24 22:10. Cả mạng chỉ gán một trạm triều là Phu An, cách tâm các đoạn từ 2719 đến 15050 m (trung bình 9481 m).
- "6 đường" chỉ tính đường chính, có tên `X` hoặc `Đường X`; không tính hẻm.
- Phân vị là vị trí của giá trị so với mọi đoạn đường: (số đoạn nhỏ hơn + 1/2 số đoạn bằng) / số đoạn có giá trị.
- Khoảng cách giữa các đoạn tính từ tâm đoạn (`ST_Centroid`, kiểu geography).

Trạng thái database sau buổi thử: `elevation_m = dem_m`, và `road_segment_risk` đã tính lại theo DEM (25154 đoạn; 4 đoạn có cao độ NULL bị bỏ qua).

## 1. DEM sau khi bỏ điểm mẫu trên mặt nước

| Chỉ số                                      | Giá trị                              |
| ------------------------------------------- | ------------------------------------ |
| Điểm mẫu (5 điểm x 25158 đoạn)              | 125790                               |
| Điểm bị loại vì là mặt nước                 | 140                                  |
| Đoạn thành NULL                             | 4 (đều không có tên)                 |
| `dem_m` min / p10 / trung vị / p90 / max    | 0.01 / 3.06 / 6.99 / 29.03 / 46.15 m |
| Đoạn thấp hơn 1.54 m                        | 55 (trước khi bỏ mặt nước: 130)      |
| Trong số đó, đoạn có tên bắt đầu bằng "Cầu" | 0                                    |

## 2. HAND và 6 đường đối chiếu

Phân bố `hand_m` trên toàn khu vực (min / p10 / trung vị / p90 / max) là 0.00 / 0.00 / 0.98 / 5.63 / 27.50 m. Theo ngưỡng: 6870 đoạn có HAND = 0, 10017 đoạn dưới 0.5 m, 12681 đoạn dưới 1 m, 14966 đoạn dưới 1.54 m, 16661 đoạn dưới 2 m. Có 4 đoạn NULL.

| Đường         | Số đoạn | `dem_m` trung vị (phân vị) | `hand_m` trung vị (phân vị) |
| ------------- | ------: | -------------------------: | --------------------------: |
| Toàn khu vực  |   25158 |               6.99 m (50%) |                0.98 m (50%) |
| Phạm Văn Đồng |     165 |               3.18 m (12%) |                0.00 m (14%) |
| Kha Vạn Cân   |     156 |               4.87 m (37%) |                0.12 m (30%) |
| Linh Đông     |      36 |               5.56 m (42%) |                1.33 m (56%) |
| Dương Văn Cam |      10 |               6.30 m (47%) |                0.97 m (50%) |
| Đặng Thị Rành |       4 |               7.35 m (51%) |                2.28 m (70%) |
| Tô Ngọc Vân   |      90 |               8.79 m (57%) |                2.39 m (71%) |

## 3. Rủi ro khi dùng HAND làm cao độ

Đây là thử nghiệm `UPDATE segment_station SET elevation_m = hand_m`, sau đó đã quay lại. Cột DEM là lần tính lại sau khi quay về `elevation_m = dem_m`, giữ ở đây làm mốc so sánh. Mỗi ô của 6 đường ghi: rủi ro trung bình / số đoạn trên 0.7.

| Chỉ số                                      | `elevation_m = dem_m` | `elevation_m = hand_m` |
| ------------------------------------------- | --------------------: | ---------------------: |
| Đoạn được tính                              |                 25154 |                  25154 |
| Rủi ro trung bình toàn mạng                 |                 0.429 |                  0.634 |
| Đoạn có rủi ro = 0                          |                  1952 |                    282 |
| Đoạn có rủi ro > 0.7                        |             34 (0.1%) |          12262 (48.7%) |
| Trong số đó, đoạn có tên bắt đầu bằng "Cầu" |                     0 |                     58 |
| Phạm Văn Đồng (165 đoạn)                    |             0.488 / 0 |            0.794 / 156 |
| Kha Vạn Cân (156 đoạn)                      |             0.476 / 0 |            0.750 / 133 |
| Linh Đông (36 đoạn)                         |             0.469 / 0 |             0.648 / 19 |
| Dương Văn Cam (10 đoạn)                     |             0.461 / 0 |              0.645 / 6 |
| Đặng Thị Rành (4 đoạn)                      |             0.460 / 0 |              0.460 / 0 |
| Tô Ngọc Vân (90 đoạn)                       |             0.451 / 0 |             0.565 / 32 |

Phân bố rủi ro cũng khác nhau. Theo DEM, 18616 đoạn nằm trong khoảng 0.40–0.50 và 4170 đoạn trong khoảng 0.50–0.60; cao nhất là 0.96. Theo HAND, rủi ro dồn vào hai cụm 0.41–0.46 và 0.70–0.83, và có 312 đoạn được làm tròn thành 1.00.

## 4. Khu chợ Thủ Đức

Tâm khu chợ là trọng tâm của 14 đoạn đường chính: 10 đoạn Dương Văn Cam và 4 đoạn Đặng Thị Rành. Tâm nằm tại (106.752417, 10.850733), cách điểm (106.7549, 10.85102) 273 m. Phần này chỉ đọc, không sửa bảng nào.

| Vùng (khoảng cách từ tâm đoạn tới tâm chợ) | Số đoạn | `dem_m` trung vị | `hand_m` trung vị |
| ------------------------------------------ | ------: | ---------------: | ----------------: |
| <= 300 m                                   |     159 |           6.28 m |            0.00 m |
| 300–1000 m                                 |    1287 |           7.59 m |            0.66 m |
| Toàn khu vực                               |   25158 |           6.99 m |            0.98 m |

## 5. Chỉ số trũng tương đối `rel_m`

`rel_m` = `dem_m` của đoạn trừ trung vị `dem_m` của các đoạn có tâm nằm trong bán kính 500 m quanh tâm đoạn đó (tính cả chính nó). Chỉ số được tính trong bảng TEMP và không ghi vào `segment_station`. Một đoạn có từ 1 đến 483 đoạn lân cận, trung vị là 285. Phân bố `rel_m` (min / p10 / trung vị / p90 / max) là -15.88 / -1.82 / 0.00 / 2.05 / 17.95 m.

| Nhóm                            | Số đoạn | `rel_m` trung vị | Phân vị |
| ------------------------------- | ------: | ---------------: | ------: |
| Toàn khu vực                    |   25154 |           0.00 m |     50% |
| Phạm Văn Đồng                   |     165 |          -1.33 m |     15% |
| Vùng <= 300 m quanh chợ (mục 4) |     159 |          -0.77 m |     26% |
| Kha Vạn Cân                     |     156 |          -0.28 m |     41% |
| Dương Văn Cam                   |      10 |          -0.07 m |     48% |
| Tô Ngọc Vân                     |      90 |           0.00 m |     50% |
| Đặng Thị Rành                   |       4 |           0.22 m |     58% |
| Linh Đông                       |      36 |           0.82 m |     72% |

Ba đoạn gần điểm (106.7549, 10.85102) nhất, đo khoảng cách tới đường của đoạn: Vòng xoay Chợ Thủ Đức (`gid` 2238, cách 4.8 m), Kha Vạn Cân (`gid` 2237, cách 5.8 m) và Vòng xoay Chợ Thủ Đức (`gid` 2239, cách 10.7 m). Cả ba có `dem_m` = 6.37 m và `hand_m` = 0.00 m; `rel_m` lần lượt là -1.94, -1.68 và -1.96 m.

## Nhận xét

Dùng riêng DEM thì khu chợ Thủ Đức không nổi bật: vùng 300 m quanh chợ thấp hơn vành 300–1000 m 1.3 m nhưng chỉ thấp hơn trung vị toàn khu vực 0.7 m, nên rủi ro theo DEM của 6 đường chỉ ở mức 0.45–0.49. HAND đánh dấu quá rộng (27% số đoạn có HAND = 0) và không cùng mốc với mực triều, nên khi đưa vào ΔH thì 48.7% mạng đường vượt 0.7, kể cả 58 đoạn cầu. `rel_m` cho thấy chợ là một chỗ trũng cục bộ, thấp hơn xung quanh 0.8 m (trung vị vùng 300 m) và khoảng 1.7–2.0 m ngay tại vòng xoay. Tuy nhiên, tín hiệu này mất đi khi lấy trung vị theo cả tuyến: Tô Ngọc Vân, Đặng Thị Rành và Linh Đông có `rel_m` trung vị từ 0.00 đến 0.82 m, và chỉ Phạm Văn Đồng thấp ở cả ba chỉ số (phân vị 12–15%). Copernicus GLO-30 là mô hình bề mặt (DSM) độ phân giải 30 m, ở khu dân cư dày đặc vẫn lẫn mái nhà và cây, nên các chênh lệch dưới khoảng 1 m cần được đối chiếu với điểm ngập thực tế trước khi đưa vào mô hình. Ngoài ra, `rel_m` ở rìa khu vực kém tin cậy vì có đoạn chỉ có 1 đoạn lân cận.
