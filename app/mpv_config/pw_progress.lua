-- PhotoWall 底部进度条（画在 mpv 视频帧上）
--
-- 为什么要自己画：沉浸/全屏时 mpv 是 WinForms 原生子窗口，永远压在 WebView2 之上，
-- 网页 DOM 浮层盖不住它；而 uosc 的时间轴要靠鼠标 hover 才会展开，mpv 用 --wid 嵌入后
-- 收不到鼠标事件，所以 uosc 永远只有一条看不见的细线。
--
-- 形态（几何固定、只动透明度，所以出现/收起不会跳、不会把画面挤一下）：
--   idle：一条淡的蓝灰进度条 + 右下角淡时间，不挡画面但一直看得见；
--   show：同位置同粗细，条变亮、时间变清楚，3 秒后自己淡回去。
-- 位置和粗细都能改：portable_config\script-opts\pw_progress.conf
--   height=0          条高（像素，0=按画面高度自动，约 0.0065h，至少 8px）
--   bottom=0          离画面底部（像素，0=自动 0.045h，至少 48px）
--   idle_alpha=175    常态不透明度（0=全透明,255=看不见）
--   show_alpha=70     展开态不透明度（越小越亮）

local mp = require 'mp'
local assdraw = require 'mp.assdraw'

local opts = { height = 0, bottom = 0, idle_alpha = 175, show_alpha = 70 }
-- 用 require 拿 options 模块（早期/精简构建里 mp.options 可能不存在，直接索引会让整个脚本加载失败）
local okopt, optmod = pcall(require, 'mp.options')
if okopt and optmod and optmod.read_options then
	pcall(optmod.read_options, opts, 'pw_progress')
end
opts.height = tonumber(opts.height) or 0
opts.bottom = tonumber(opts.bottom) or 0
opts.idle_alpha = tonumber(opts.idle_alpha) or 175
opts.show_alpha = tonumber(opts.show_alpha) or 70

local SHOW_MS = 3000
local FADE_MS = 190          -- 淡入淡出时长，靠 ass \t 做，不用改几何
local overlay = mp.create_osd_overlay('ass-events')
local mode = 'off'           -- off / idle / show
local timer = nil
local last_frac = -1
local last_mode = nil

local function fmt(t)
	if not t or t < 0 then t = 0 end
	local s = math.floor(t % 60)
	local m = math.floor(t / 60) % 60
	local h = math.floor(t / 3600)
	if h > 0 then return string.format('%d:%02d:%02d', h, m, s) end
	return string.format('%02d:%02d', m, s)
end

local function hex2(a) return string.format('%02X', math.max(0, math.min(255, math.floor(a)))) end

local function render(animate)
	local w, h = mp.get_osd_size()
	if not w or w <= 0 or not h or h <= 0 then return end
	local dur = mp.get_property_number('duration', 0) or 0
	local pos = mp.get_property_number('time-pos', 0) or 0
	if dur <= 0 then return end
	local frac = math.max(0, math.min(1, pos / dur))
	local big = (mode == 'show')

	-- 几何固定：两种形态一模一样，只有透明度不同，所以切换时不会"长大缩小"
	local barh = opts.height > 0 and opts.height or math.max(8, math.floor(h * 0.0065))
	local my = opts.bottom > 0 and opts.bottom or math.max(48, math.floor(h * 0.045))
	local mx = math.max(0, math.floor(w * 0.012))
	local x1, x2 = mx, w - mx
	local y2 = h - my
	local y1 = y2 - barh

	local a_track = big and 90 or opts.idle_alpha
	local a_play = big and 0 or math.max(0, opts.idle_alpha - 40)
	local a_text = big and 16 or (opts.idle_alpha + 20)
	-- 只有"切换形态"那一次才从全透明淡到目标值（\t 渐变）；
	-- 平时跟随进度的重绘直接给目标透明度，否则每秒都会闪一下。
	local from = animate and '&HFF&' or nil
	local function fade(target)
		if from then
			return '\\1a' .. from .. string.format('\\t(0,%d,\\1a&H%s&)', FADE_MS, hex2(target))
		end
		return '\\1a&H' .. hex2(target) .. '&'
	end
	local t_track, t_play, t_text = fade(a_track), fade(a_play), fade(a_text)

	local ass = assdraw.ass_new()

	-- 轨道：白，常态淡、展开亮
	ass:new_event()
	ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HFFFFFF&' .. t_track .. '}')
	ass:draw_start()
	ass:rect_cw(x1, y1, x2, y2)
	ass:draw_stop()

	-- 已播放：主题蓝 #8AB4F8（ass 是 BGR 序）
	if frac > 0 then
		ass:new_event()
		ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HF8B48A&' .. t_play .. '}')
		ass:draw_start()
		ass:rect_cw(x1, y1, x1 + (x2 - x1) * frac, y2)
		ass:draw_stop()
	end

	-- 时间固定在右下角（不换位置、不换字号），只改透明度，所以也不会跳
	ass:new_event()
	ass:append(string.format(
		'{\\an2\\pos(%d,%d)\\fs%d\\bord1.2\\shad0\\1c&HFFFFFF&\\3c&H000000&\\3a&H50&%s}',
		x2, y1 - math.max(6, math.floor(h * 0.007)),
		math.max(14, math.floor(h * 0.014)), t_text))
	ass:append(fmt(pos) .. ' / ' .. fmt(dur))

	overlay.res_x, overlay.res_y = w, h
	overlay.data = ass.text
	overlay:update()

	last_frac = frac
	last_mode = mode
end

local function to_idle()
	if timer then timer:kill() timer = nil end
	mode = 'idle'
	render(true)
end

-- 页面发 pw-progress 1 / 0 / off：
--   1   = 展开（鼠标动了），3 秒后自己淡回去
--   0   = 常态（静止，仍看得见进度）
--   off = 整个撤掉（窗口内大图态用网页那条控制栏，不要两条）
-- 注意 handler 只收一个参数就是消息值；写 function(_, arg) 会把 "0" 吃掉、永远当成 1。
mp.register_script_message('pw-progress', function(arg)
	local want = tostring(arg or '1')
	if want == 'off' then
		if timer then timer:kill() timer = nil end
		mode = 'off'
		last_mode = 'off'
		overlay:remove()
		return
	end
	if want == '0' or want == 'idle' then
		to_idle()
		return
	end
	if mode ~= 'show' then
		mode = 'show'
		render(true)
	end
	if timer then timer:kill() end
	timer = mp.add_timeout(SHOW_MS / 1000, to_idle)
end)

-- 常驻重绘：0.6s 一次，进度几乎没变就不重画。
-- 每次 update 都要重新合成一层 ASS，4K 下频繁合成会明显掉帧（用户反馈"卡"）。
mp.add_periodic_timer(0.6, function()
	if mode == 'off' then return end
	local dur = mp.get_property_number('duration', 0) or 0
	if dur <= 0 then return end
	local pos = mp.get_property_number('time-pos', 0) or 0
	local frac = math.max(0, math.min(1, pos / dur))
	if last_mode == mode and math.abs(frac - last_frac) < 0.0015 then return end
	render()
end)

mp.register_event('file-loaded', function()
	if mode ~= 'off' then render() end
end)
