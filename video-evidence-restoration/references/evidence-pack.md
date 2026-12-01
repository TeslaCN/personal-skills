# 证据包结构与披露

证据包的目标：让第三方只拿到这个目录，就能复核"做了什么、用了什么数据、结论的边界在哪里"。

## 1. 目录结构

```
01_original/          原始文件只读副本（视频、原始帧、导出片段）
02_clip/              与结论相关的原始片段（注明导出命令与参数）
03_reference/         清晰参考帧、读数与校验记录（多帧一致/人工复核/OCR 记录）
04_identity/          同一性材料（连续轨迹帧序列、时间线、外观特征）
05_evidence_restore/  证据级复原（只依赖观测）
    S_obs.png / S_obs.npy
    forward_check.png
    per_frame_log.json / .csv
    params.json / run.log
    scripts/（或脚本哈希）
06_illustrative/      展示性材料（可选，单独目录）
    video.mp4 / stills/
    DISCLOSURE.md
07_method/            方法说明、环境版本、复现命令、披露声明
manifest.json         文件清单 + SHA-256 + original/derived 标记
```

## 2. manifest 字段

`scripts/evidence_manifest.py` 生成的 `manifest.json` 建议包含：

```json
{
  "generated_at": "<ISO8601>",
  "tool": {"name": "...", "version": "..."},
  "environment": {"os": "...", "ffmpeg": "...", "python": "..."},
  "items": [
    {"path": "01_original/xxx.mp4", "role": "original", "sha256": "...", "bytes": 123, "note": "只读副本"},
    {"path": "05_evidence_restore/S_obs.png", "role": "derived", "sha256": "...", "bytes": 123,
     "method": "observation-only multi-frame deconvolution", "parameters": "params.json"}
  ],
  "commands": ["<复现命令>"],
  "disclosure": "07_method/DISCLOSURE.md"
}
```

- `original` 项必须是"未修改副本"，并在备注里写明原始来源与哈希取得时间；
- 派生项写清方法与参数文件；
- 任何引入先验/生成模型的文件必须标记 `role: "illustrative"`。

## 3. 披露声明模板

```markdown
# 声明

本证据包包含两类材料：

1. 原始材料（01/02/03/04）：未修改的原始视频/帧、原始片段与读数记录、同一性材料。
2. 复原材料：
   - 05_evidence_restore/ 为证据级复原：仅使用目标时段的真实观测像素与几何/运动模糊/光度模型，
     初始化不含参考牌面内容，未使用生成式模型或训练权重。其结论边界见方法报告。
   - 06_illustrative/（如有）为展示材料：处理中注入了参考时段的外观/已知文本先验，
     仅用于说明与辅助辨认，不作为目标时段观测独立的证据。

所有派生文件的生成脚本、参数、环境版本与逐帧日志见 05/07 目录与 manifest.json。
原始文件哈希见 manifest.json，原始文件本身未做任何修改。
```

## 4. 结论措辞示例

- 证据级可读：`在目标时段观测中，经前向一致复原与字符级验证，字符结构可支持文本 X（逐字符置信度见报告）；仍需人工复核。`
- 证据级不可读：`目标区域存在与字符尺度一致的明暗结构（前向残差接近噪声，合成回路证明算法有效），但过曝削顶/运动模糊导致信息损失不可逆，无法独立读出内容。`
- 展示级：`本段为基于参考外观先验的展示性增强，仅用于说明"若接受参考读数，目标时段与之一致"，不构成观测证据。`

## 5. 存档与版本

- 脚本、参数、报告一起进版本控制；每次交付打 tag；
- 保留中间结果（对齐矩阵、PSF、光度系数），便于第三方复算；
- 不覆盖旧版本；修订以新目录/新版本号出现，并在 manifest 中记录父子关系。
