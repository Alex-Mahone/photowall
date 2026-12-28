import io
p = r'C:\Users\Jeff\Code\apps\photowall\src\docs\提交记录.md'
s = io.open(p, encoding='utf-8', newline='').read()
anchor = '<!-- 新的提交记录插在这行下面，越新越靠上 -->'
assert s.count(anchor) == 1
entry = """
## [00:55] 导入：浏览框支持勾选多个文件夹，一次导几个目录

- **诉求**：用户要「选择目录下的一部分文件夹」——例如 `D:\\Users\\Jeff\\Pictures\\iCloud 照片` 下那 10 个下载批次，
  只想挑其中几个导。随后又说这一步里那几行路径文字「不需要」。
- **改法**：
  - 后端 `_media_walk` 收**根列表**（互相包含的只走外层一遍；批内再按名字+大小去重，
    几个选中目录互为副本时只导一份）；`imp_scan`/`imp_start` 改收 `dirs`，新增 `_imp_roots()` 统一校验
    （不存在、磁盘根、整理库自身都在这里挡）；接口 `dirs` 优先、`dir` 兼容旧调用。
  - 前端浏览页：每行左边加勾选框，**点行 = 勾选/取消，右侧 › 或双击 = 进下一层**；
    上方一行「已选 N 个：… 清空」；右下角按钮随选中数变成「导入选中的 N 个文件夹」，
    一个没勾时仍是「选定此文件夹」；`impScan` 收字符串或数组，请求体发 `dirs`。
  - `openImport` 不清空上次记忆的单一路径，但选择集合只属于这次浏览（重开后从零开始）；
    第一步不再显示那块「已选 N 个文件夹 + 完整路径」的清单（用户要求去掉）。
- **实测**：在 `iCloud 照片` 里勾 3 个子目录 → 按钮变「导入选中的 3 个文件夹」；进第一步后
  核对跑起来 total=6618（4 个根，其中父目录包含子目录，已按规则只走外层），云文件 0。
  截图 `pw_multisel2.png`。
- **回退**：`git revert` 本条 + 上一条 `ab75eaf`。

"""
entry = entry.replace('\n', '\r\n')
s = s.replace(anchor, anchor + entry)
io.open(p, 'w', encoding='utf-8', newline='').write(s)

c = r'C:\Users\Jeff\Code\apps\photowall\src\CHANGELOG.md'
t = io.open(c, encoding='utf-8', newline='').read()
N = '\r\n' if '\r\r\n' in t else '\n'
anchor2 = '### 页面' + N + N
assert anchor2 in t
ins = ('- **导入可以一次挑几个文件夹**：浏览框每行左边有勾选框，点一行勾选（可多选），'
       '右侧 `›` 或双击进下一层，右上那行显示「已选 N 个：…」，勾完点「导入选中的 N 个文件夹」；'
       '一次没勾就是原来那样只选当前这一层。几个选中目录互相包含时只走外层一遍，'
       '互为副本的文件本批只导一份。' + N + N).replace('\n', N)
t = t.replace(anchor2, anchor2 + ins, 1)
io.open(c, 'w', encoding='utf-8', newline='').write(t)
print('ok')
