-- Executable coverage for bridge_follow.lua ("Follow audiobook"). KOReader, the
-- connection child and the clock are faked; the scheduler is stepped by hand.

local plugin_dir = assert(arg[1], "plugin directory argument required")
package.path = plugin_dir .. "/?.lua;" .. package.path

local now, queue, shown, top, children, refreshed = 1000, {}, {}, nil, {}, {}
os.time = function() return math.floor(now) end

local function stub(name, value)
    package.preload[name] = function() return value end
end

local PluginShare = {}
stub("pluginshare", PluginShare)
stub("ui/event", { new = function(_, name, arg1) return { name = name, arg = arg1 } end })
stub("ffi/util", {
    template = function(text, ...)
        local values = { ... }
        return (text:gsub("%%(%d)", function(n) return tostring(values[tonumber(n)]) end))
    end,
    runInSubProcess = function()
        children[#children + 1] = { terminated = false }
        return #children, #children
    end,
    isSubProcessDone = function(pid) return children[pid].terminated end,
    terminateSubProcess = function(pid) children[pid].terminated = true end,
    getNonBlockingReadSize = function() return 0 end,
    writeToFD = function() return true end,
    sleep = function() end,
})
local Geom = {}
function Geom:new(rect)
    rect.combine = function(a) return a end
    return rect
end
stub("ui/geometry", Geom)
stub("ui/size", { line = { thick = 3 } })
stub("ffi/blitbuffer", { COLOR_BLACK = "black" })
stub("ui/widget/infomessage", { new = function(_, o) o.kind = "info"; return o end })
stub("ui/widget/notification", { new = function(_, o) o.kind, o.toast = "toast", true; return o end })
stub("ui/trapper", { wrap = function(_, fn) fn() end })

local UIManager = {}
function UIManager:show(widget) shown[#shown + 1] = widget end
function UIManager:close(widget) widget.closed = true end
function UIManager:forceRePaint() shown[#shown].painted = true end
function UIManager:scheduleIn(delay, fn, ...)
    queue[#queue + 1] = { at = now + delay, fn = fn, args = { ... } }
end
function UIManager:nextTick(fn) self:scheduleIn(0, fn) end
function UIManager:unschedule(fn)
    for i = #queue, 1, -1 do
        if queue[i].fn == fn then table.remove(queue, i) end
    end
end
function UIManager:setDirty(_, mode, area) refreshed[#refreshed + 1] = { mode = mode, area = area } end
function UIManager:getTopmostVisibleWidget() return top end
local touches = 0
UIManager.event_hook = { execute = function(_, name) if name == "InputEvent" then touches = touches + 1 end end }
stub("ui/uimanager", UIManager)

local WidgetContainer = {}
function WidgetContainer:extend(o)
    self.__index = self
    return setmetatable(o, self)
end
function WidgetContainer:new(o)
    self.__index = self
    setmetatable(o, self)
    if o.init then o:init() end
    return o
end
stub("ui/widget/container/widgetcontainer", WidgetContainer)
stub("string.buffer", { encode = function() return "" end, decode = function() return {} end })
stub("ffi", { C = { close = function() end, read = function() return 0 end } })
stub("logger", { warn = function() end, info = function() end, dbg = function() end })
stub("ui/time", { boottime_or_monotonic = function() return now end, to_s = function(t) return t end })
stub("gettext", function(text) return text end)

for _, name in ipairs({ "bridge_api_client", "bridge_sweep", "bridge_sync_coordinator", "ui/network/manager" }) do
    stub(name, {})
end

local BridgeFollow = require("bridge_follow")
local BridgeMenu = require("bridge_menu")

-- Runs everything due within `seconds`, in time order.
local function advance(seconds)
    local until_at = now + seconds
    for _step = 1, 100000 do
        local index
        for i, task in ipairs(queue) do
            if task.at <= until_at and (not index or task.at < queue[index].at) then index = i end
        end
        if not index then
            now = until_at
            return
        end
        local task = table.remove(queue, index)
        now = math.max(now, task.at)
        task.fn(table.unpack(task.args))
    end
    error("scheduler did not settle")
end

-- Xpointers are "x/<page>/<offset>"; a page holds 1000 characters.
local function xp(page, offset) return string.format("x/%d/%d", page, offset) end
local function parse(pointer)
    local page, offset = pointer:match("^x/(%d+)/(%d+)$")
    return tonumber(page), tonumber(offset)
end
local function chars(a, b)
    local page_a, off_a = parse(a)
    local page_b, off_b = parse(b)
    return (page_b * 1000 + off_b) - (page_a * 1000 + off_a)
end

local function sentence(start, stop, pos0, pos1, length)
    return { start, stop, pos0, pos1, length or chars(pos0, pos1) }
end
local function onPage(page, start, stop)
    return sentence(start or 0, stop or 500, xp(page, 100), xp(page, 200))
end

-- A fresh follow object with its own reader. `opts` overrides plugin settings.
local function new(opts)
    opts = opts or {}
    if not opts.keep_world then
        queue, shown, children = {}, {}, {}
        PluginShare.pause_auto_suspend = nil
        touches = 0
    end
    local w = { turns = {}, pushes = {}, pulls = 0, closes = 0, stats = {}, saved = {},
        ended = 0, started = 0, registered = 0, drawn = 0 }

    local document = { file = "/books/a.epub", page = 1 }
    function document:getCurrentPage() return self.page end
    function document:getVisiblePageNumberCount() return 1 end
    function document:getPageFromXPointer(pointer) return (parse(pointer)) end
    function document:getPageXPointer(page) return xp(page, 0) end
    function document:isXPointerInDocument() return true end
    function document:getTextFromXPointers(a, b) return string.rep("a", chars(a, b)) end
    function document:getScreenBoxesFromPositions() return { require("ui/geometry"):new({ x = 0, y = 10, w = 100, h = 20 }) } end

    local view = { view_mode = "page", footer = { percent_finished = 0.25 }, dialog = {} }
    function view:registerViewModule(_, module)
        w.registered = w.registered + 1
        module.view = self
    end
    function view:drawHighlightRect() w.drawn = w.drawn + 1 end

    local KOSync = {}
    KOSync.__index = KOSync
    function KOSync:updateProgress(_, interactive) w.pushes[#w.pushes + 1] = { interactive = interactive } end
    function KOSync:getProgress() w.pulls = w.pulls + 1 end
    function KOSync:_onCloseDocument() w.closes = w.closes + 1 end
    KOSync.onCloseDocument = KOSync._onCloseDocument

    local Statistics = {}
    Statistics.__index = Statistics
    function Statistics:onPageUpdate(page) w.stats[#w.stats + 1] = page end
    function Statistics:insertDB() end
    function Statistics:resetVolatileStats() end

    local ui = {
        -- KOReader's saved place: moved by going somewhere, never by a new layout.
        rolling = { xpointer = xp(1, 0), getLastProgress = function(rolling) return rolling.xpointer end },
        document = document,
        view = view,
        dimen = { h = 1000 },
        highlight = {},
        kosync = setmetatable({ settings = { auto_sync = true } }, KOSync),
        statistics = setmetatable({}, Statistics),
        doc_settings = {
            saveSetting = function(_, key, value) w.saved[key] = value end,
            readSetting = function(_, key) return w.saved[key] end,
            delSetting = function(_, key) w.saved[key] = nil end,
        },
    }

    local plugin = {
        api = {},
        follow_turn_pages = opts.follow_turn_pages ~= false,
        follow_highlight = opts.follow_highlight ~= false,
        follow_shading = opts.follow_shading == true,
        follow_lead = 0,
        logInfo = function() end,
        _saveSettings = function() w.settings_saved = (w.settings_saved or 0) + 1 end,
        _lookUpThisBook = function() return { abs_id = "a1" } end,
        endSession = function() w.ended = w.ended + 1 end,
        startSession = function() w.started = w.started + 1 end,
    }

    local follow = BridgeFollow:new{ plugin = plugin, ui = ui }
    function ui:handleEvent(event)
        assert(event.name == "GotoXPointer", "only GotoXPointer may turn pages, got " .. event.name)
        document.page, self.rolling.xpointer = parse(event.arg), event.arg
        w.turns[#w.turns + 1] = document.page
        follow:onPageUpdate()
    end
    follow._receive = function()
        local message = w.inbox
        w.inbox = nil
        return message
    end
    top = ui
    w.follow, w.ui, w.document, w.plugin = follow, ui, document, plugin
    return w
end

local function playing(sentences, position, status)
    return { status = status or "playing", position = position or 1, rate = 1, at = now,
        source = "BookOrbit", version = 1, sentences = sentences }
end

local function send(w, message)
    w.inbox = message
    advance(1)
    assert(w.inbox == nil, "the message was never read")
end

-- Opens, starts and feeds one sentence on `page` (the book is open on page 1).
local function following(page, opts)
    local w = new(opts)
    w.follow:onReaderReady()
    w.follow:start()
    send(w, playing({ onPage(page or 2) }))
    return w
end

local function readerTurns(w, page)
    w.document.page, w.ui.rolling.xpointer = page, xp(page, 0)
    w.follow:onPageUpdate()
    advance(0)
end

local function scheduledTicks(follow)
    local count = 0
    for _, task in ipairs(queue) do
        if task.fn == follow.tick_action then count = count + 1 end
    end
    return count
end

local function said(pattern)
    for _, widget in ipairs(shown) do
        if widget.text:find(pattern, 1, true) then return true end
    end
    return false
end

local function countSaid(text)
    local count = 0
    for _, widget in ipairs(shown) do
        if widget.text == text then count = count + 1 end
    end
    return count
end

-- The "Follow audiobook" menu as KOReader would draw it now: { { text, item }, ... }.
local function followMenu(w)
    w.plugin.ui, w.plugin.follow = w.ui, w.follow
    w.plugin._refreshMenu = function() w.refreshed = (w.refreshed or 0) + 1 end
    w.plugin._promptForSetting = function(_, _, _, _, setter) w.enter = setter end
    for _, item in ipairs(BridgeMenu.build(w.plugin).sub_item_table) do
        if item.text == "Follow audiobook" then
            local rows, by_text = {}, {}
            for i, row in ipairs(item.sub_item_table) do
                rows[i] = row.text or row.text_func()
                by_text[rows[i]] = row
                assert(row.help_text, "menu item without help: " .. rows[i])
            end
            return rows, by_text
        end
    end
    error("Follow audiobook is not in the menu")
end

local function marked(w) return w.follow.boxes ~= nil and #w.follow.boxes > 0 end

local tests = {}
local function test(name, fn) tests[#tests + 1] = { name, fn } end

test("turns to the narrated sentence, marks it and keeps the old place", function()
    local w = following(2)
    assert(w.document.page == 2, "page was not turned")
    assert(marked(w) and w.follow.marked == xp(2, 100), "sentence was not marked")
    local lines = {}
    w.follow:paintTo({ paintRect = function(_, ...) lines[#lines + 1] = table.concat({ ... }, " ") end }, 0, 0)
    assert(#lines == 1 and lines[1] == "0 29 100 3 black", "the line was not painted")
    assert(w.follow.anchor.xpointer == xp(1, 0), "anchor is not the place before the first turn")
    assert(w.follow.anchor.percent_finished == 0.25, "anchor lost the percentage")
    assert(w.follow:ownsPage(), "ownsPage() must be true")
    send(w, playing({ onPage(3) }))
    assert(w.document.page == 3 and w.follow.anchor.xpointer == xp(1, 0), "a later turn moved the anchor")
end)

test("the line comes and goes without a flashing refresh, shading refreshes the whole sentence", function()
    local w = following(1)
    local function refreshes(next_sentence)
        refreshed = {}
        send(w, playing({ next_sentence }))
        return refreshed
    end
    -- The old line and the new one, never the text above them.
    local two = refreshes(sentence(0, 500, xp(1, 300), xp(1, 400)))
    assert(#two == 2, "expected two refreshes, got " .. #two)
    for _, refresh in ipairs(two) do
        assert(refresh.mode == "fast" and refresh.area.y == 29 and refresh.area.h == 3, "refreshed more than the line")
    end
    assert(#refreshes(sentence(0, 500, xp(1, 300), xp(1, 400))) == 0, "refreshed an unchanged mark")

    w.plugin.follow_shading = true
    two = refreshes(sentence(0, 500, xp(1, 300), xp(1, 400)))
    assert(#two == 2 and two[1].mode == "fast" and two[2].mode == "ui" and two[2].area.h == 20, "the style did not change")
    w.follow:paintTo({}, 0, 0)
    assert(w.drawn == 1, "the shading was not painted")
    w.follow:stop()
    assert(refreshed[#refreshed].mode == "ui" and refreshed[#refreshed].area.h == 20, "the shading was not removed")
end)

test("progress sync and statistics are held back while anchored", function()
    local w = following(2)
    local kosync = w.ui.kosync
    kosync:updateProgress(false, false)
    assert(#w.pushes == 0 and not said("wasn't sent"), "automatic push must be dropped silently")
    kosync:updateProgress(true, true)
    assert(#w.pushes == 0 and said("wasn't sent"), "asked-for push must be refused with a message")
    kosync:getProgress(false, false)
    assert(w.pulls == 0, "automatic pull passed through")
    kosync:getProgress(true, true)
    assert(w.pulls == 1, "a pull the reader asked for must pass")
    kosync:_onCloseDocument()
    kosync:onCloseDocument()
    assert(w.closes == 0 and #w.pushes == 0, "closing pushed the narrator's page")
    local records = #w.stats
    w.ui.statistics:onPageUpdate(2)
    assert(#w.stats == records, "statistics recorded a narrator's page")
end)

test("onSaveSettings writes the anchor, and nothing without one", function()
    local w = new()
    w.follow:onSaveSettings()
    assert(next(w.saved) == nil, "wrote settings without an anchor")
    w = following(2)
    w.follow:onSaveSettings()
    assert(w.saved.last_xpointer == xp(1, 0), "xpointer not restored")
    assert(w.saved.percent_finished == 0.25, "percentage not restored")
end)

test("stopping keeps the anchor until the reader turns a page", function()
    local w = following(2)
    w.follow:stop()
    assert(w.follow:ownsPage(), "stop released the anchor")
    w.ui.kosync:updateProgress(false, false)
    assert(#w.pushes == 0 and w.started == 0, "stop let progress through")
    readerTurns(w, 3)
    assert(not w.follow:ownsPage(), "reader's page turn did not release the anchor")
    w.ui.kosync:updateProgress(false, false)
    w.ui.kosync:getProgress(false, false)
    w.ui.kosync:_onCloseDocument()
    assert(#w.pushes == 1 and w.pulls == 1 and w.closes == 1, "progress sync still held back")
    assert(rawget(w.ui.statistics, "onPageUpdate") == nil, "statistics method not restored")
    local records = #w.stats
    w.ui.statistics:onPageUpdate(3)
    assert(#w.stats == records + 1, "statistics no longer record")
    assert(w.started == 1, "reading session not restarted")
end)

-- Live on a Kindle, 2026-12-31: the page read before following was sent again at the first turn, and
-- ten seconds later the audiobook that was playing was put back there.
test("the place from before following is not sent while the audiobook plays", function()
    local w = new()
    w.follow:onReaderReady()
    readerTurns(w, 3)
    w.follow:start()
    send(w, playing({ onPage(5) }))
    send(w, playing({ onPage(6) }))
    assert(#w.pushes == 0, "sent the place from before following")
    assert(w.ended == 1, "reading session not ended")
    w.follow:onSaveSettings()
    assert(w.saved.last_xpointer == xp(3, 0), "the reader's place is not kept")
end)

test("a hand-turned page pauses turning, can be undone, and the fifth ends following", function()
    local w = following(2)
    readerTurns(w, 7)
    assert(w.follow.away, "not away")
    send(w, playing({ onPage(2) }))
    assert(w.document.page == 7 and #w.turns == 1, "turned while the reader was away")
    w.follow:returnToNarration()
    assert(w.document.page == 2 and not w.follow.away, "did not return to the narration")
    advance(0)
    for page = 10, 13 do readerTurns(w, page) end
    assert(w.follow.active and w.follow:ownsPage(), "ended before the fifth page")
    readerTurns(w, 14)
    assert(not w.follow.active and not w.follow:ownsPage(), "fifth page did not end following")
    assert(said("reading on your own") and w.started == 1, "no message or session")
    assert(scheduledTicks(w.follow) == 0, "tick left scheduled")
end)

test("a re-layout is not a reader's page turn", function()
    local w = following(2)
    -- A new font renumbers the pages, with or without DocumentRerendered; the place stays.
    local function relayout(page)
        w.document.page = page
        w.follow:onPageUpdate()
        advance(0)
    end
    relayout(2)
    assert(marked(w), "the mark was not drawn again")
    relayout(4)
    assert(not w.follow.away and w.follow.own_pages == 0, "re-layout counted as a turn")
    w.follow:stop()
    relayout(6)
    assert(w.follow:ownsPage(), "re-layout released the anchor")
    readerTurns(w, 7)
    assert(not w.follow:ownsPage(), "the next real turn was missed")
end)

test("pages turned by hand while the audiobook is paused are the reader's own", function()
    local w = following(2)
    send(w, playing({ onPage(2) }, 1, "paused"))
    assert(w.follow:ownsPage(), "a pause alone released the anchor")
    readerTurns(w, 3)
    assert(w.follow.active and w.follow.away, "did not leave the reader alone")
    assert(not w.follow:ownsPage() and w.started == 1, "the reader's page is still held back")
    w.ui.kosync:updateProgress(false, false)
    assert(#w.pushes == 1, "progress still held back")
    w.follow:onSaveSettings()
    assert(next(w.saved) == nil, "saved another place than the reader's")
    readerTurns(w, 4)
    send(w, playing({ onPage(2) }))
    assert(w.document.page == 4, "pulled the reader back")
    w.follow:returnToNarration()
    assert(w.document.page == 2 and w.follow.anchor.xpointer == xp(4, 0), "anchor is not the last page read by hand")
end)

test("with page turning switched off every page is the reader's own", function()
    local w = following(2)
    w.plugin.follow_turn_pages = false
    readerTurns(w, 3)
    assert(w.follow.active and not w.follow:ownsPage(), "the reader's page is still held back")
end)

test("following goes on by itself once the narration reaches the reader's page", function()
    local w = following(2)
    readerTurns(w, 3)
    assert(w.follow.away and not w.follow.kept_awake, "not away")
    send(w, playing({ onPage(3) }))
    assert(not w.follow.away and w.follow.own_pages == 0, "still away")
    assert(w.follow.kept_awake, "keep-awake not restored")
    send(w, playing({ onPage(4) }))
    assert(w.document.page == 4, "did not go on")
end)

test("nothing is turned or judged while the reader is scrolling", function()
    local w = following(2)
    UIManager.currently_scrolling = true
    w.follow:onPosUpdate()
    send(w, playing({ onPage(5) }))
    assert(w.document.page == 2, "turned under the reader's finger")
    UIManager.currently_scrolling = nil
    w.ui.rolling.xpointer = xp(2, 700)
    advance(1)
    assert(w.follow.away and w.follow.own_pages == 0, "scroll within the page was not noticed, or counted as a page")
end)

test("the mark is where the sentence is once scrolling ends", function()
    local w = following(2)
    local y = 50
    function w.document:getScreenBoxesFromPositions()
        return { require("ui/geometry"):new({ x = 0, y = y, w = 100, h = 20 }) }
    end
    UIManager.currently_scrolling = true
    w.follow:onPosUpdate()
    advance(0.6)
    assert(#(w.follow.boxes or {}) == 0, "marked while the page is moving")
    y = 130
    w.follow:onPosUpdate()
    UIManager.currently_scrolling = nil
    advance(1)
    assert(w.follow.boxes[1].y == 130, "the mark stayed at " .. w.follow.boxes[1].y)
end)

test("nothing moves before the audiobook is heard playing", function()
    local w = new()
    w.follow:onReaderReady()
    w.follow:start()
    send(w, playing({ onPage(9) }, 1, "waiting"))
    send(w, playing({ onPage(9) }, 1, "paused"))
    assert(w.document.page == 1 and not w.follow:ownsPage() and w.ended == 0, "moved without playback")
    readerTurns(w, 3)
    assert(w.follow.active and not w.follow.away, "a page read while waiting is not looking around")
    send(w, playing({ onPage(9) }))
    assert(w.document.page == 9 and w.follow.anchor.xpointer == xp(3, 0), "did not go to the narration")
end)

test("reading on without the audiobook ends following", function()
    local w = new()
    w.follow:onReaderReady()
    w.follow:start()
    send(w, playing({ onPage(20) }, 1, "waiting"))
    for page = 2, 6 do readerTurns(w, page) end
    assert(not w.follow.active and said("reading on your own"), "still waiting after five pages")
end)

test("the reader can go to the narration before it plays, menu or not", function()
    local w = new({ follow_turn_pages = false })
    w.follow:onReaderReady()
    w.follow:start()
    send(w, playing({ onPage(9) }, 1, "waiting"))
    top = {}
    w.follow:returnToNarration()
    assert(w.document.page == 1, "turned under the open menu")
    top = w.ui
    advance(2)
    assert(w.document.page == 9 and w.follow:ownsPage(), "did not go to the narration")
    send(w, playing({ onPage(12) }, 1, "waiting"))
    assert(w.document.page == 9, "asked once, turned twice")

    top = {}
    w.follow:returnToNarration()
    top = w.ui
    readerTurns(w, 20)
    advance(2)
    assert(w.document.page == 20, "a page turned after asking was taken back")
end)

test("after playback a pause is followed, silence is not", function()
    local w = following(5)
    send(w, playing({ onPage(3) }, 1, "waiting"))
    assert(w.document.page == 5, "turned back to the last confirmed place")
    send(w, playing({ onPage(3) }, 1, "paused"))
    assert(w.document.page == 3, "did not follow a jump made while paused")
end)

test("a second suspend cancels the resume that is under way", function()
    local w = following(2)
    w.follow:onSuspend()
    w.follow:onResume()
    advance(1)
    w.follow:onSuspend()
    advance(10)
    assert(not w.follow.active and #children == 1 and #queue == 0, "resumed while asleep")
    w.follow:onResume()
    advance(2)
    assert(w.follow.active and #children == 2, "the reader never stopped following")

    for _, finish in ipairs({ "stop", "onCloseDocument", "onCloseWidget" }) do
        w = following(2)
        w.follow:onSuspend()
        w.follow:onResume()
        w.follow[finish](w.follow)
        advance(10)
        assert(not w.follow.active and #children == 1 and #queue == 0, finish .. " left the resume scheduled")
    end
end)

test("the same wrong sentence sent again is still one wrong sentence", function()
    local w = following(2)
    for _i = 1, 5 do send(w, playing({ sentence(0, 500, xp(3, 100), xp(3, 200), 400) })) end
    assert(w.follow.active, "one wrong sentence stopped following")
end)

test("no turn under another widget or during a selection", function()
    local w = following(2)
    top = {}
    send(w, playing({ onPage(3) }))
    assert(w.document.page == 2, "turned under a dialog")
    top = { toast = true }
    advance(1)
    assert(w.document.page == 3, "a toast must not block turning")
    top = w.ui
    w.ui.highlight.hold_pos = {}
    send(w, playing({ onPage(4) }))
    assert(w.document.page == 3, "turned during a selection")
    w.ui.highlight.hold_pos = nil
    advance(1)
    assert(w.document.page == 4, "did not turn after the selection")
end)

test("a sentence across a page break turns at the break", function()
    local w = new()
    w.follow:onReaderReady()
    w.follow:start()
    -- Half of the text is before the break: 10 s + 20 s / 2.
    send(w, playing({ sentence(10, 30, xp(1, 900), xp(2, 100)) }, 12))
    advance(6)
    assert(w.document.page == 1, "turned before the break was read")
    advance(2)
    assert(w.document.page == 2, "did not turn after the break")
end)

test("three wrong sentences in a row stop following, one does not", function()
    local function wrong(offset) return playing({ sentence(0, 500, xp(1, offset), xp(1, offset + 100), 300) }) end
    local w = following(1)
    send(w, wrong(200))
    assert(w.follow.active and not marked(w), "one mismatch must only remove the mark")
    send(w, playing({ onPage(1) }))
    send(w, wrong(300))
    send(w, wrong(400))
    assert(w.follow.active, "a good sentence must reset the count")
    send(w, wrong(500))
    assert(not w.follow.active and said("differs from the one"), "no stop after three mismatches")
    assert(scheduledTicks(w.follow) == 0, "tick left scheduled")
end)

test("each refusal stops with its own message", function()
    local cases = {
        { 409, "not_matched_yet", "has not matched" },
        { 409, "coarse_alignment", "too rough" },
        { 409, "different_ebook", "another copy" },
        { 409, "no_ebook", "can't open the ebook" },
        { 409, "no_player", "no audiobook app" },
        { 409, nil, "can't be followed" },
        { 401, nil, "refused this device's login" },
        { 404, nil, "Update BookBridge" },
    }
    for _, case in ipairs(cases) do
        local w = following(1)
        send(w, { refused = case[1], reason = case[2] })
        assert(not w.follow.active and said(case[3]), "no message for " .. case[1] .. " " .. tostring(case[2]))
        assert(#shown == 1, "expected one message")
        assert(scheduledTicks(w.follow) == 0 and children[1].terminated, "still ticking or connected")
    end
end)

test("the device is kept awake by counting as touched, never by pausing its auto-suspend", function()
    -- On a Kindle, PluginShare.pause_auto_suspend left the autosuspend check rescheduling itself for
    -- the same moment once 15 minutes had passed without a touch, and the reader froze.
    local w = following(2)
    w.follow.sentences = { onPage(2, 0, 100000) }
    advance(20)
    send(w, playing({ onPage(2, 0, 100000) }))
    advance(20)
    send(w, playing({ onPage(2, 0, 100000) }))
    advance(25)
    assert(touches >= 3, "KOReader's shortest auto-suspend, one minute, would run out")
    assert(PluginShare.pause_auto_suspend == nil, "auto-suspend was paused")
    local before = touches
    send(w, playing({ onPage(2, 0, 100000) }, 10, "paused"))
    advance(40)
    send(w, playing({ onPage(2, 0, 100000) }, 10, "paused"))
    advance(40)
    assert(touches <= before + 1, "kept awake while nothing plays")
end)

test("silence loses the connection until a message arrives", function()
    local w = following(2)
    assert(w.follow.kept_awake == true, "device may sleep while playing")
    advance(40)
    assert(w.follow.state == "playing", "lost too early")
    advance(7)
    assert(w.follow.state == "lost", "not lost after the silence")
    assert(not marked(w) and not w.follow.kept_awake, "mark or keep-awake left")
    local turns = #w.turns
    w.follow.sentences = { onPage(9) }
    advance(5)
    assert(#w.turns == turns, "turned while lost")
    send(w, playing({ onPage(3) }))
    assert(w.follow.state == "playing" and w.document.page == 3 and marked(w), "did not resume")
    assert(w.follow.kept_awake == true, "keep-awake not restored")
end)

test("suspend disconnects and a short nap resumes", function()
    local w = following(2)
    w.follow:onSuspend()
    assert(not w.follow.active and children[1].terminated, "still connected while asleep")
    assert(scheduledTicks(w.follow) == 0, "tick left scheduled")
    now = now + 60
    w.follow:onResume()
    advance(2)
    assert(w.follow.active and #children == 2, "did not resume")

    w.follow:onSuspend()
    now = now + 1801
    w.follow:onResume()
    advance(2)
    assert(not w.follow.active and #children == 2, "resumed after a long nap")

    w = following(2)
    w.follow:stop()
    w.follow:onSuspend()
    w.follow:onResume()
    advance(2)
    assert(not w.follow.active and #children == 1, "resumed although following was off")
end)

test("closing the book leaves nothing running", function()
    local w = following(2)
    w.follow:onCloseDocument()
    assert(children[1].terminated and scheduledTicks(w.follow) == 0, "left running")
    local next_w = new({ keep_world = true })
    next_w.follow:onReaderReady()
    assert(not next_w.follow.active and not next_w.follow:ownsPage(), "carried over without a reload")
end)

test("KOReader's reload carries on with the same anchor", function()
    local w = following(2)
    local anchor = w.follow.anchor
    w.follow:onPreserveCurrentSession()
    w.follow:onSaveSettings()
    assert(w.saved.last_xpointer == nil, "the reload would not open at the narration")
    w.follow:onCloseDocument()
    assert(children[1].terminated and scheduledTicks(w.follow) == 0, "left running")
    local next_w = new({ keep_world = true })
    next_w.saved, next_w.document.page, next_w.ui.rolling.xpointer = w.saved, 2, xp(2, 0)
    next_w.follow:onReaderReady()
    assert(next(w.saved) == nil, "the kept anchor was left in the book's settings")
    assert(next_w.follow.active and next_w.follow.abs_id == "a1", "did not carry on")
    assert(next_w.follow.anchor == anchor, "anchor changed")
    next_w.ui.kosync:updateProgress(false, false)
    assert(#next_w.pushes == 0, "new reader's progress sync not held back")
    next_w.follow:stop()
end)

test("a crash during KOReader's reload does not make the narration the reader's place", function()
    local w = following(2)
    w.follow:onPreserveCurrentSession()
    w.follow:onCloseDocument()
    w.follow:onSaveSettings()
    now = now + 3600
    local next_w = new({ keep_world = true })
    next_w.saved, next_w.document.page, next_w.ui.rolling.xpointer = w.saved, 2, xp(2, 0)
    next_w.follow:onReaderReady()
    assert(not next_w.follow.active and next_w.follow:ownsPage(), "anchor lost")
    next_w.follow:onSaveSettings()
    assert(next_w.saved.last_xpointer == xp(1, 0), "saved the narrator's page")
end)

test("page turning and highlighting can each be switched off", function()
    local w = following(1, { follow_turn_pages = false })
    assert(marked(w), "not marked")
    send(w, playing({ onPage(3) }))
    assert(#w.turns == 0 and not w.follow:ownsPage(), "turned although switched off")
    w = following(2, { follow_highlight = false })
    assert(w.document.page == 2 and not marked(w), "highlight switch ignored")
end)

test("gestures flip each option, save it and say so", function()
    local w = following(2)
    w.follow:onBridgeSyncFollowToggle("follow_highlight")
    advance(1)
    assert(not marked(w) and w.settings_saved == 1 and said("Mark the sentence being read: off"), "marking stayed on")
    w.follow:onBridgeSyncFollowToggle("follow_highlight")
    advance(1)
    assert(marked(w) and w.settings_saved == 2 and said("Mark the sentence being read: on"), "marking stayed off")
    w.follow:onBridgeSyncFollowLead(1.5)
    assert(w.plugin.follow_lead == 1.5 and w.settings_saved == 3 and said("Timing: 1.5 s early"), "timing not set")
end)

test("a gesture goes to the narration, and says so when nothing is followed", function()
    local w = following(2)
    readerTurns(w, 7)
    w.follow:onBridgeSyncGoToNarration()
    assert(w.document.page == 2, "did not go to the narration")
    w.follow:stop()
    readerTurns(w, 7)
    w.follow:onBridgeSyncGoToNarration()
    assert(w.document.page == 7 and said("Not following an audiobook"), "moved although not following")
end)

test("the menu says what following is doing", function()
    local w = new()
    local function status() return (followMenu(w))[1] end
    assert(table.concat(followMenu(w), "|") == "Not following an audiobook|Start following|Go to the narration|"
        .. "Sentence mark: Underline|Turn pages automatically|Timing: 0 s early", table.concat(followMenu(w), "|"))
    w.follow:onReaderReady()
    local _, items = followMenu(w)
    items["Start following"].callback()
    assert(status() == "Connecting to BookBridge", status())
    send(w, playing({ onPage(2) }, 1, "waiting"))
    assert(status() == "Waiting for BookOrbit to report playback", status())
    local message = playing({ onPage(2) })
    message.rate = 1.25
    send(w, message)
    local rows = followMenu(w)
    assert(rows[1] == "Following BookOrbit · 1.25×" and rows[2] == "Stop following", rows[1])
    send(w, playing({ onPage(2) }, 1, "paused"))
    assert(status() == "BookOrbit is paused", status())
    send(w, playing({}))
    assert(status() == "No matching text for this part", status())
    send(w, playing({ onPage(2) }))
    readerTurns(w, 9)
    assert(status() == "Page turns paused while you look around", status())
    advance(60)
    assert(status() == "No connection to BookBridge", status())
end)

test("a standstill is explained once it has lasted, and once only", function()
    local w = following(2)
    send(w, playing({ onPage(2) }, 1, "paused"))
    advance(5)
    send(w, playing({ onPage(2) }))
    assert(#shown == 0, "a short pause was announced")
    for round = 1, 2 do
        send(w, playing({ onPage(2) }, 1, "paused"))
        advance(30)
        assert(countSaid("BookOrbit is paused") == round and #shown == round, "a pause was not announced once")
        send(w, playing({ onPage(2) }))
    end

    shown = {}
    send(w, playing({}))
    advance(20)
    send(w, playing({ onPage(2) }))
    send(w, playing({}))
    advance(20)
    assert(countSaid("No matching text for this part") == 1 and #shown == 1, "a part without text was not announced once")

    shown = {}
    advance(60)
    assert(countSaid("No connection to BookBridge") == 1 and #shown == 1, "the lost connection was not announced once")
end)

test("waiting at the start is announced once, and nothing disturbs a reader who looks around", function()
    local w = new()
    w.follow:onReaderReady()
    w.follow:start()
    send(w, playing({ onPage(2) }, 1, "waiting"))
    advance(30)
    assert(countSaid("Waiting for BookOrbit to report playback") == 1 and #shown == 1, "waiting was not announced once")
    send(w, playing({ onPage(2) }))
    readerTurns(w, 7)
    shown = {}
    send(w, playing({ onPage(2) }, 1, "paused"))
    advance(30)
    assert(#shown == 0, "announced a pause to somebody reading elsewhere")

    w = new()
    w.follow:onReaderReady()
    w.follow:start()
    advance(12)
    assert(countSaid("Connecting to BookBridge") == 1, "a server that doesn't answer was not mentioned")
end)

test("going to the narration where no text matches says so and goes there later", function()
    local w = following(2)
    readerTurns(w, 7)
    send(w, playing({}))
    shown = {}
    w.follow:onBridgeSyncGoToNarration()
    advance(20)
    assert(w.document.page == 7 and countSaid("No matching text yet: the page will follow") == 1 and #shown == 1,
        "the tap was not answered once")
    send(w, playing({ onPage(3) }))
    assert(w.document.page == 3, "did not go to the next matched sentence")

    advance(60)
    shown = {}
    w.follow:onBridgeSyncGoToNarration()
    assert(countSaid("No connection to BookBridge") == 1, "the tap without a connection was not answered")
end)

-- Codex, 2026-12-31: the tap said "no connection", and the page jumped long after.
test("a request that can't be answered does not turn a page later", function()
    local w = following(1, { follow_turn_pages = false })
    advance(60)
    w.follow:onBridgeSyncGoToNarration()
    assert(countSaid("No connection to BookBridge") >= 1, "the tap was not answered")
    send(w, playing({ onPage(42) }, 1, "waiting"))
    assert(w.document.page == 1, "jumped after the connection came back")
    w = following(2)
    readerTurns(w, 7)
    advance(60)
    w.follow:onBridgeSyncGoToNarration()
    send(w, playing({ onPage(42) }))
    assert(w.document.page == 7 and w.follow.away, "took a reader who looks around away from their page")

    -- Asked where no text matches: only as long as the audiobook plays on.
    w = following(1, { follow_turn_pages = false })
    send(w, playing({}))
    w.follow:onBridgeSyncGoToNarration()
    send(w, playing({ onPage(3) }))
    assert(w.document.page == 3, "did not go to the next sentence")
    send(w, playing({}))
    w.follow:onBridgeSyncGoToNarration()
    send(w, playing({}, 1, "paused"))
    advance(20)
    send(w, playing({ onPage(42) }))
    assert(w.document.page == 3, "jumped after a pause")
    send(w, playing({}, 1, "paused"))
    shown = {}
    w.follow:onBridgeSyncGoToNarration()
    assert(countSaid("No matching text for this part") == 1, "promised a page while nothing plays")

    -- Switching the page turns off takes back what was still to come.
    w = following(2)
    send(w, playing({}))
    w.follow:onBridgeSyncGoToNarration()
    advance(1)
    w.follow:onBridgeSyncFollowToggle("follow_turn_pages")
    send(w, playing({ onPage(42) }))
    assert(w.document.page == 2, "turned although switched off")
end)

test("without a connection the one gesture for everything still stops", function()
    local w = following(2)
    readerTurns(w, 7)
    advance(60)
    assert(w.follow.away and w.follow.state == "lost", "not the case to test")
    w.follow:onBridgeSyncFollowAudiobook()
    assert(not w.follow.active, "could not be stopped")
end)

test("what a tap has explained is not explained again", function()
    local w = following(2)
    readerTurns(w, 7)
    advance(60)
    shown = {}
    w.follow:onBridgeSyncGoToNarration()
    advance(30)
    assert(countSaid("No connection to BookBridge") == 1 and #shown == 1, "the lost connection was announced twice")

    -- Relinked to other audio: nobody knows the place any more.
    w = following(2)
    local message = playing({}, 1, "waiting")
    message.position, shown = nil, {}
    send(w, message)
    w.follow:onBridgeSyncGoToNarration()
    advance(30)
    assert(countSaid("Waiting for BookOrbit to report playback") == 1 and #shown == 1, "waiting was announced twice")
end)

test("a pause that turns into silence is explained as such", function()
    local w = following(2)
    send(w, playing({ onPage(2) }, 1, "paused"))
    advance(15)
    send(w, playing({ onPage(2) }, 1, "waiting"))
    advance(15)
    assert(countSaid("BookOrbit is paused") == 1 and countSaid("Waiting for BookOrbit to report playback") == 1
        and #shown == 2, "the change was not explained")
end)

test("missing text is explained once per start, also across a nap and KOReader's reload", function()
    local text = "No matching text for this part"
    local w = following(2)
    send(w, playing({}))
    advance(15)
    assert(countSaid(text) == 1, "not explained")
    w.follow:onSuspend()
    w.follow:onResume()
    advance(3)
    assert(w.follow.active, "did not resume")
    send(w, playing({}))
    advance(15)
    assert(countSaid(text) == 1, "explained again after a nap")
    w.follow:onPreserveCurrentSession()
    w.follow:onSaveSettings()
    w.follow:onCloseDocument()
    local next_w = new({ keep_world = true })
    next_w.saved, next_w.document.page, next_w.ui.rolling.xpointer = w.saved, 2, xp(2, 0)
    next_w.follow:onReaderReady()
    assert(next_w.follow.active, "did not carry on")
    send(next_w, playing({}))
    advance(15)
    assert(countSaid(text) == 1, "explained again after a reload")
    next_w.follow:stop()
    next_w.follow:start()
    send(next_w, playing({}))
    advance(15)
    assert(countSaid(text) == 2, "not explained after a new start")
end)

test("following with everything switched off says so", function()
    local text = "Sentence mark and page turns are both off"
    local w = following(2)
    w.follow:onBridgeSyncFollowToggle("follow_highlight")
    advance(1)
    assert(countSaid(text) == 0, "the pages still turn")
    w.follow:onBridgeSyncFollowToggle("follow_turn_pages")
    advance(5)
    assert(countSaid(text) == 1 and (followMenu(w))[1] == text, "not explained once")

    -- Also to a reader who had turned a page: there are no page turns left to pause.
    w = following(2)
    readerTurns(w, 7)
    local _, items = followMenu(w)
    items["Turn pages automatically"].callback()
    items["Sentence mark: Underline"].sub_item_table[1].callback()
    advance(5)
    assert(countSaid(text) == 1, "not explained after looking around")

    w = following(2, { follow_highlight = false, follow_turn_pages = false })
    advance(5)
    assert(countSaid(text) == 1, "not explained at the start")
end)

test("the reader who stops hears how to read on from the narrated page", function()
    for _, stop in ipairs({ "menu", "gesture" }) do
        local w = following(2)
        if stop == "menu" then
            local _, items = followMenu(w)
            items["Stop following"].callback()
        else
            w.follow:onBridgeSyncFollowAudiobook()
        end
        assert(not w.follow.active and countSaid("Stopped. Turn a page to continue reading from here.") == 1, "not explained: " .. stop)
    end
    -- Nothing was turned, so the page is the reader's own already.
    local w = following(1)
    w.follow:onBridgeSyncFollowAudiobook()
    assert(countSaid("Stopped following the audiobook") == 1 and #shown == 1, "explained without a reason")

    w = following(2)
    send(w, { refused = 401 })
    assert(#shown == 1 and said("refused this device's login") and said("until you turn a page"), "an unasked stop was not explained")
end)

test("the sentence mark is one choice of three", function()
    local w = following(1)
    local function choose(name)
        local rows, items = followMenu(w)
        for _, choice in ipairs(items[rows[4]].sub_item_table) do
            if choice.text == name then choice.callback() end
        end
        local checked = {}
        for _, choice in ipairs(items[rows[4]].sub_item_table) do
            assert(choice.radio and choice.help_text, "not a choice with help: " .. choice.text)
            if choice.checked_func() then checked[#checked + 1] = choice.text end
        end
        assert(#checked == 1 and checked[1] == name, "chose " .. name .. ", got " .. table.concat(checked, ","))
        assert((followMenu(w))[4] == "Sentence mark: " .. name, (followMenu(w))[4])
        advance(1)
    end
    choose("Shading")
    assert(marked(w) and w.follow.boxes.shaded and w.settings_saved == 1 and w.refreshed == 1, "not shaded")
    choose("Off")
    assert(not marked(w), "still marked")
    -- The gesture that switches the mark brings back the one chosen last.
    w.follow:onBridgeSyncFollowToggle("follow_highlight")
    advance(1)
    assert(marked(w) and w.follow.boxes.shaded, "the chosen mark was forgotten")
    choose("Underline")
    assert(marked(w) and not w.follow.boxes.shaded, "not underlined")
end)

test("timing reads early or late", function()
    local w = following(1)
    w.follow:onBridgeSyncFollowLead(-0.5)
    assert(said("Timing: 0.5 s late") and (followMenu(w))[6] == "Timing: 0.5 s late", (followMenu(w))[6])
    local _, items = followMenu(w)
    items["Timing: 0.5 s late"].callback()
    w.enter("0.3")
    assert(w.plugin.follow_lead == 0.3 and (followMenu(w))[6] == "Timing: 0.3 s early", (followMenu(w))[6])
end)

test("ten start/stop cycles leave nothing behind", function()
    local w = new()
    for _ = 1, 10 do
        w.follow:start()
        send(w, playing({ onPage(1) }))
        w.follow:stop()
    end
    assert(#children == 10, "expected ten connections")
    for _, child in ipairs(children) do assert(child.terminated, "a child was left running") end
    assert(scheduledTicks(w.follow) == 0 and #queue == 0, "something is still scheduled")
    assert(w.registered == 1, "view module registered " .. w.registered .. " times")
end)

test("somebody else's auto-suspend pause is left alone", function()
    local w = new()
    PluginShare.pause_auto_suspend = true
    w.follow:start()
    send(w, playing({ onPage(1) }))
    w.follow:stop()
    assert(PluginShare.pause_auto_suspend == true, "cleared another owner's pause")
end)

test("Audiobook time here names the chapter and the time, plain and divided by the speed", function()
    local w = following(2)
    w.follow.rate = 1.25
    local asked = {}
    local function answered(text) return shown[#shown].text:find(text, 1, true) ~= nil end
    function w.document:compareXPointers(a, b)
        local page_a, offset_a = parse(a)
        local page_b, offset_b = parse(b)
        local first, second = page_a * 100000 + offset_a, page_b * 100000 + offset_b
        return second > first and 1 or second < first and -1 or 0
    end
    function w.plugin.api:followSentences(abs_id, fragment)
        asked[#asked + 1] = fragment
        return true, 200, {
            sentences = { sentence(4000, 4010, xp(7, 300), xp(7, 400)), sentence(3990, 4000, xp(7, 100), xp(7, 300)),
                sentence(3980, 3990, xp(6, 0), xp(7, 100)) },
            chapters = { { 0, 3600, "One" }, { 3600, 9000, "Two" } },
        }
    end
    w.follow:showAudiobookTime(xp(7, 250))
    -- 3990 s is 390 s into the second chapter. BookOrbit shows that as 6:30 at any speed; a player that
    -- divides by 1.25 shows 5:12, and 53:12 for the book.
    assert(answered("Two") and answered("0:06:30 (0:05:12 at 1.25×) into the chapter"), "chapter time: " .. shown[#shown].text)
    assert(answered("1:06:30 (0:53:12 at 1.25×) from the start of the book"), "book time missing")
    w.follow.rate = 1
    w.follow:showAudiobookTime(xp(7, 250))
    assert(answered("0:06:30 into the chapter") and answered("1:06:30 from the start") and not answered("×"), "speed at 1x")
    w.follow:showAudiobookTime(xp(7, 350))
    assert(#asked == 1 and asked[1] == 1, "the chapter's sentences were fetched again")
    -- Twelve pages on nothing was matched: the last sentence's time is not this place's.
    w.follow:showAudiobookTime(xp(19, 0))
    assert(answered("no audiobook time for this place. The last sentence before") and answered("1:06:40 from"), "gap not told")
    w.follow:showAudiobookTime(xp(7, 350))
    assert(not answered("no audiobook time"), "a timed sentence was called untimed")
    -- Read out at 58 s of a chapter that ends at 60 it belongs there; mostly after the end, to the next.
    w.follow.fragments[1].sentences = { sentence(3598, 3599.5, xp(7, 100), xp(7, 200)), sentence(3599.5, 3606, xp(7, 200), xp(7, 300)) }
    w.follow:showAudiobookTime(xp(7, 150))
    assert(answered("One\n0:59:58 into"), "last sentence of a chapter: " .. shown[#shown].text)
    w.follow:showAudiobookTime(xp(7, 250))
    assert(answered("Two\n0:00:00 into"), "first sentence of a chapter: " .. shown[#shown].text)
    function w.plugin.api:followSentences() return false, 503, nil end
    w.follow.fragments = {}
    w.follow:showAudiobookTime(xp(7, 250))
    assert(answered("did not answer"), "no word about a failure")
    w.follow:showAudiobookTime(nil)
    assert(answered("no audiobook time"), "no word about a typed word")
    function w.plugin.api:followSentences() return true, 200, { sentences = {}, chapters = {} } end
    w.follow:showAudiobookTime(xp(7, 250))
    assert(answered("no audiobook time"), "no word about a place without a time")
    function w.plugin.api:followSentences()
        return true, 200, { sentences = { sentence(60, 70, xp(7, 100), xp(7, 300)) }, chapters = {} }
    end
    -- The book may be matched again between two follows.
    w.follow:stop()
    w.follow:start()
    w.follow:showAudiobookTime(xp(7, 250))
    assert(answered("0:01:00 from the start"), "answered from before the last start")
    local messages = #shown
    w.follow:stop()
    w.follow:showAudiobookTime(xp(7, 250))
    assert(#shown == messages, "answered while not following")
end)

test("Audiobook time here is a button in the dictionary and the selection menu, and says that it asks", function()
    local w, button, build = new(), nil, nil
    w.ui.dictionary = { addToDictButtons = function(_, spec) button = spec end }
    w.ui.highlight.addToHighlightDialog = function(_, _, builder) build = builder end
    w.follow:onReaderReady()
    assert(button and build, "a button is missing")
    assert(not button.show_func(), "offered while not following")
    w.follow:start()
    send(w, playing({ onPage(1) }))
    assert(button.show_func(), "not offered while following")
    local place, asked, closed = "/body/DocFragment[12]/body/p[3]/text().5", {}, 0
    function w.document:compareXPointers(a, b) return a == b and 0 or 1 end
    function w.plugin.api:followSentences(abs_id, fragment)
        local waiting = shown[#shown]
        assert(waiting.text == "Asking BookBridge…" and waiting.painted and not waiting.closed, "no word while waiting")
        asked[#asked + 1] = abs_id .. " " .. fragment
        return true, 200, { sentences = { sentence(60, 70, place, place, 9) }, chapters = {} }
    end
    local function pressed(press)
        w.follow.fragments = {}
        press()
        assert(asked[#asked] == "a1 12", "asked for " .. tostring(asked[#asked]))
        assert(shown[#shown - 1].closed, "still asking")
        assert(shown[#shown].text:find("0:01:00 from the start", 1, true), shown[#shown].text)
    end
    w.ui.highlight.selected_text = { pos0 = place }
    pressed(function() button.callback({ onClose = function() closed = closed + 1 end }) end)
    local choice = build({ selected_text = { pos0 = place }, onClose = function() closed = closed + 1 end })
    assert(choice.show_in_highlight_dialog_func(), "not offered for a selection")
    pressed(choice.callback)
    assert(closed == 2, "a window was left open")
end)

for _, case in ipairs(tests) do
    local ok, err = xpcall(case[2], debug.traceback)
    if not ok then
        io.stderr:write("FAIL: " .. case[1] .. "\n" .. err .. "\n")
        os.exit(1)
    end
end
print("BridgeSync follow-audiobook tests passed")
