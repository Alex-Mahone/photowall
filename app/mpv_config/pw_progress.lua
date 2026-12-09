-- PhotoWall 底部进度条（画在 mpv 视频帧上）
--
-- 为什么要自己画：沉浸/全屏时 mpv 是 WinForms 原生子窗口，永远压在 WebView2 之上，
-- 网页 DOM 浮层盖不住它；而 uosc 的时间轴要靠鼠标 hover 才会展开，mpv 用 --wid 嵌入后
-- 收不到鼠标事件，所以 uosc 永远只有一条看不见的细线。
--
-- 这里用两层形态代替：
--   idle（常态）：底部一条 5px 细线，轨道半透明白 + 已播主题蓝，不挡画面但一直看得见；
--   show（鼠标动）：加厚到 10px、提亮、中间显示 00:12 / 01:22，3 秒后自动回落 idle。
-- 常态细线由 periodic timer 跟随播放进度重绘，所以"进度"本身也一直是动的。

local mp = require 'mp'
local assdraw = require 'mp.assdraw'

local SHOW_MS = 3000
local overlay = mp.create_osd_overlay('ass-events')
local mode = 'off'   -- 默认不画：窗口内大图态用网页那条控制栏，等页面切沉浸再开
local timer = nil

local function fmt(t)
	if not t or t < 0 then t = 0 end
	local s = math.floor(t % 60)
	local m = math.floor(t / 60) % 60
	local h = math.floor(t / 3600)
	if h > 0 then return string.format('%d:%02d:%02d', h, m, s) end
	return string.format('%02d:%02d', m, s)
end

local function render()
	local w, h = mp.get_osd_size()
	if not w or w <= 0 or not h or h <= 0 then return end
	local dur = mp.get_property_number('duration', 0) or 0
	local pos = mp.get_property_number('time-pos', 0) or 0
	if dur <= 0 then return end
	local frac = math.max(0, math.min(1, pos / dur))
	local big = (mode == 'show')

	local barh = big and math.max(10, math.floor(h * 0.007)) or math.max(6, math.floor(h * 0.0045))
	-- 两种形态底边对齐（都离画面底部约 3%），展开时只往上长，不会上下跳；
	-- 也别贴太死：屏幕全屏时窗口底部可能被任务栏压住十几像素。
	local mx = big and math.floor(w * 0.03) or 0
	local my = math.max(26, math.floor(h * 0.03))
	local x1, x2 = mx, w - mx
	local y2 = h - my
	local y1 = y2 - barh

	-- 常态也要"一眼看得见"：轨道接近半透明白、已播段不透明蓝；展开态再加厚提亮
	local track_a = big and '&H55&' or '&H66&'
	local play_a = '&H00&'

	local ass = assdraw.ass_new()

	-- 轨道：半透明白
	ass:new_event()
	ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HFFFFFF&\\1a' .. track_a .. '}')
	ass:draw_start()
	ass:rect_cw(x1, y1, x2, y2)
	ass:draw_stop()

	-- 已播放：主题蓝 #8AB4F8（ass 是 BGR 序）
	if frac > 0 then
		ass:new_event()
		ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HF8B48A&\\1a' .. play_a .. '}')
		ass:draw_start()
		ass:rect_cw(x1, y1, x1 + (x2 - x1) * frac, y2)
		ass:draw_stop()
	end

	-- 常态：时间写成右侧一小行淡字，省得"只有一条线不知道播到哪"；展开：居中大字
	if big then
		ass:new_event()
		ass:append(string.format(
			'{\\an2\\pos(%d,%d)\\fs%d\\bord1.5\\shad0\\1c&HFFFFFF&\\3c&H000000&}',
			math.floor((x1 + x2) / 2), y1 - math.floor(h * 0.012),
			math.max(16, math.floor(h * 0.020))))
		ass:append(fmt(pos) .. ' / ' .. fmt(dur))
	else
		ass:new_event()
		ass:append(string.format(
			'{\\an2\\pos(%d,%d)\\fs%d\\bord1.2\\shad0\\1c&HFFFFFF&\\1a&H30&\\3c&H000000&\\3a&H60&}',
			x2, y1 - math.max(6, math.floor(h * 0.008)),
			math.max(13, math.floor(h * 0.013))))
		ass:append(fmt(pos) .. ' / ' .. fmt(dur))
	end

	overlay.res_x, overlay.res_y = w, h
	overlay.data = ass.text
	overlay:update()
end

local function to_idle()
	if timer then timer:kill() timer = nil end
	mode = 'idle'
	render()
end

-- 页面发 pw-progress 1 / 0 / off：
--   1   = 展开（鼠标动了）
--   0   = 常态细线（静止，仍看得见进度）
--   off = 整个撤掉（窗口内大图态，用网页那条控制栏，不要两条）
-- 注意 handler 只收一个参数就是消息值；写 function(_, arg) 会把 "0" 吃掉、永远当成 1。
mp.register_script_message('pw-progress', function(arg)
	local want = tostring(arg or '1')
	if want == 'off' then
		if timer then timer:kill() timer = nil end
		mode = 'off'
		overlay:remove()
		return
	end
	if want == '0' or want == 'idle' then
		to_idle()
		return
	end
	mode = 'show'
	render()
	if timer then timer:kill() end
	timer = mp.add_timeout(SHOW_MS / 1000, to_idle)
end)

-- 常驻重绘：细线跟着进度走，展开态的时间也一起走。
-- 暂停时也重画（2.5 次/秒，代价很低）—— 否则 mpv 自己清一次 OSD，暂停中就一直是空的。
mp.add_periodic_timer(0.4, function()
	if mode == 'off' then return end
	render()
end)

mp.register_event('file-loaded', function()
	if mode ~= 'off' then render() end
end)

mp.register_event('seek', function()
	if mode == 'idle' then render() end
end)
