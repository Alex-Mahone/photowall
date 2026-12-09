-- PhotoWall 底部进度条
-- 沉浸/全屏时视频铺满整个画面，网页 DOM 压不到 mpv 原生窗口上，
-- 所以进度条由 mpv 自己画在视频帧上：页面用 IPC 发 script-message pw-progress 唤起，
-- 底部一条蓝色进度 + 时间，2.6 秒后自动消失（不打扰看画面）。

local mp = require 'mp'
local assdraw = require 'mp.assdraw'

local DURATION = 2.6
local overlay = mp.create_osd_overlay('ass-events')
local timer = nil

local function fmt(t)
	if not t or t < 0 then t = 0 end
	local s = math.floor(t % 60)
	local m = math.floor(t / 60) % 60
	local h = math.floor(t / 3600)
	if h > 0 then return string.format('%d:%02d:%02d', h, m, s) end
	return string.format('%02d:%02d', m, s)
end

local function hide()
	timer = nil
	overlay:remove()
end

local function show()
	local w, h = mp.get_osd_size()
	if not w or w <= 0 or not h or h <= 0 then return end
	local dur = mp.get_property_number('duration', 0) or 0
	local pos = mp.get_property_number('time-pos', 0) or 0
	if dur <= 0 then return end
	local frac = math.max(0, math.min(1, pos / dur))

	local barh = math.max(6, math.floor(h * 0.006))
	local mx = math.floor(w * 0.03)
	local my = math.floor(h * 0.05)
	local x1, x2 = mx, w - mx
	local y2 = h - my
	local y1 = y2 - barh

	local ass = assdraw.ass_new()

	-- 轨道：半透明白
	ass:new_event()
	ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HFFFFFF&\\1a&HAA&}')
	ass:draw_start()
	ass:rect_cw(x1, y1, x2, y2)
	ass:draw_stop()

	-- 已播放：主题蓝 #8AB4F8（ass 是 BGR 序）
	if frac > 0 then
		ass:new_event()
		ass:append('{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HF8B48A&\\1a&H00&}')
		ass:draw_start()
		ass:rect_cw(x1, y1, x1 + (x2 - x1) * frac, y2)
		ass:draw_stop()
	end

	-- 时间文字，压在进度条上方居中
	ass:new_event()
	ass:append(string.format(
		'{\\an2\\pos(%d,%d)\\fs%d\\bord1.5\\shad0\\1c&HFFFFFF&\\3c&H000000&}',
		math.floor((x1 + x2) / 2), y1 - math.floor(h * 0.012),
		math.max(16, math.floor(h * 0.020))))
	ass:append(fmt(pos) .. ' / ' .. fmt(dur))

	overlay.res_x, overlay.res_y = w, h
	overlay.data = ass.text
	overlay:update()

	if timer then timer:kill() end
	timer = mp.add_timeout(DURATION, hide)
end

mp.register_script_message('pw-progress', show)
