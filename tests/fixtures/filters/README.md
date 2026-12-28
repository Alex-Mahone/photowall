# 滤镜回归夹具

`tests/filter_regression.py` 专用的小体积测试图，全部放在这里，不依赖真实图库，也不会修改原图。
由仓库内 `--serve` 子进程复制到隔离临时数据目录后测试。

| 文件 | 尺寸 | 用途 |
| --- | --- | --- |
| `sunset_boat.jpg` | 800×533 | 高反差夕阳海面（暗部/红蓝块与死黑阈值） |
| `portrait_cake.jpg` | 800×533 | 室内人像肤色（导出比对与编辑组合） |
| `park_lake.jpg` | 800×600 | 公园绿植湖水（绿色块阈值） |
| `industrial_sky.jpg` | 800×600 | 工业钢构蓝天（高对比/蓝天） |
| `pano_wide.jpg` | 1600×267 | 6:1 实拍宽幅裁切，极端画幅 |
| `tall_portrait.jpg` | 260×1562 | 1:6 实拍竖幅裁切，极端画幅 |
| `tiny.jpg` | 160×107 | 160px 小图 |
| `transparent.png` | 640×480 RGBA | 合成半透明 PNG（导出须保留 alpha） |
| `real.heic` | 244,076 B | 真实 HEIC 输入 |

说明：

- 4 张典型图取自真实拍摄照片，缩到 800px 长边，仅用于滤镜观感/数值回归，不能代表原图完整分辨率。
- RAW 原片体积大（约 47MB），不随仓库保存：默认读取
  `C:\Users\Jeff\Pictures\整理库\01_拍摄照片\2023\2023-03\_DSC2804.ARW`，可用环境变量 `PW_TEST_RAW` 指定；
  找不到时跳过 RAW 项。RAW 按产品设计不支持直接编辑/导出，测试验证的是前端明确提示 + 导出接口明确 JSON 拒绝。
- 更新夹具后先单独运行 `python tests/filter_regression.py`，确认 7 个 section 全部通过。