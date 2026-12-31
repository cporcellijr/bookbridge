--[[--
Follow audiobook: marks the sentence being narrated and turns the pages with it.

BookBridge says where the audiobook is and when the next sentences come; one forked
child keeps that connection so the reader never waits for the network. Between its
messages this module counts on by itself.

Pages turned here are the narrator's, not the reader's. From the first one until the
reader turns a page while nothing else is turning them, the reading position from before
it is the one that is saved, and neither KOReader's progress sync nor the reading
statistics hear of the pages in between.

The ideas of a clock on the device, of splitting a sentence at a page break and of
painting through a view module come from BookFollow (MIT,
https://github.com/ratherDashing/bookfollow).
]]

local Blitbuffer = require("ffi/blitbuffer")
local Event = require("ui/event")
local FFIUtil = require("ffi/util")
local Geom = require("ui/geometry")
local InfoMessage = require("ui/widget/infomessage")
local Notification = require("ui/widget/notification")
local Size = require("ui/size")
local Trapper = require("ui/trapper")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local buffer = require("string.buffer")
local ffi = require("ffi")
local logger = require("logger")
local time = require("ui/time")
local _ = require("gettext")
local T = FFIUtil.template

-- How long BookBridge may hold a request while nothing changes; the connection is lost
-- when nothing at all was heard for clearly longer.
local HOLD_SECONDS = 25
local SILENCE_SECONDS = 45
local TICK_SECONDS = 0.25
local IDLE_TICK_SECONDS = 1
-- Often enough for KOReader's shortest auto-suspend, one minute.
local AWAKE_POKE_SECONDS = 30
-- A pause between two sentences keeps the first one marked; a longer stretch has no text.
local GAP_SECONDS = 5
-- Sentences in a row that are not in this EPUB as BookBridge knows it.
local MAX_MISMATCHES = 3
-- Pages turned by hand after which the reader is reading, not looking around.
local OWN_PAGES = 5
-- How long the mark stands still before the reader is told why.
local STANDSTILL_SECONDS = 10
-- A nap longer than this ends following.
local LONGEST_NAP_SECONDS = 1800

local REFUSALS = {
    not_matched_yet = _("BookBridge has not matched this book's text to an audiobook yet."),
    coarse_alignment = _("BookBridge's match for this book is too rough to follow. Realign it in BookBridge first."),
    different_ebook = _("The audiobook was matched to another copy of this ebook. Realign the book in BookBridge first."),
    no_ebook = _("BookBridge can't open the ebook this audiobook was matched to."),
    no_player = _("BookBridge has no audiobook app connected for this book."),
}
local WRONG_COPY = _("This copy of the book differs from the one BookBridge matched to the audiobook, so it can't be followed. Get the book again with Sync books.")
local NO_TEXT = _("No matching text for this part")

local function clock()
    return time.to_s(time.boottime_or_monotonic())
end

local BridgeFollow = WidgetContainer:extend{
    name = "bridgesync_follow",
    plugin = nil,
    ui = nil,
    -- The gestures that switch something; their names in KOReader's gesture list.
    toggles = {
        follow_highlight = _("Mark the sentence being read"),
        follow_shading = _("Shade the sentence instead of underlining it"),
        follow_turn_pages = _("Turn pages automatically"),
    },
}

-- The book to go on following in the reader that opens next: KOReader reloads a book to
-- finish a font or layout change.
local reopening = nil
-- Where the book keeps the reader's own place during such a reload.
local ANCHOR_KEY = "bridgesync_follow_anchor"

function BridgeFollow:init()
    self.active = false
    self.state = "waiting"
    self.sentences = {}
    self.tick_action = function() self:_tick() end
    self.resume_action = function()
        self.resuming = false
        if self.ui.document and not self.active then self:_begin() end
    end
end

-- The connection: a child process that writes what BookBridge answers into a pipe

local function writeMessage(fd, message)
    local body = buffer.encode(message)
    return FFIUtil.writeToFD(fd, string.format("%08d", #body) .. body)
end

local function runLink(api, abs_id, fd)
    local version, failures = nil, 0
    while true do
        local ok, code, answer = api:followBook(abs_id, version, version and HOLD_SECONDS or 0)
        local message
        if ok then
            version, failures = answer.version, 0
            answer.at = clock()
            message = answer
        elseif code == 401 or code == 404 or code == 409 then
            message = { refused = code, reason = type(answer) == "table" and answer.reason or nil }
        end
        if message and (not writeMessage(fd, message) or message.refused) then return end
        if not ok then
            failures = failures + 1
            FFIUtil.sleep(math.min(2 ^ failures, 15))
        end
    end
end

local function reap(pid)
    if not FFIUtil.isSubProcessDone(pid) then
        UIManager:scheduleIn(1, reap, pid)
    end
end

function BridgeFollow:_connect()
    local api, abs_id = self.plugin.api, self.abs_id
    local pid, fd = FFIUtil.runInSubProcess(function(_pid, write_fd)
        self.plugin._in_subprocess = true
        api.log_callback = nil
        runLink(api, abs_id, write_fd)
    end, true)
    if not pid then
        logger.warn("Bridge Sync follow: could not start the connection:", fd)
        return false
    end
    self.pid, self.fd, self.received = pid, fd, ""
    self.heard_at, self.connected_at = clock(), clock()
    return true
end

function BridgeFollow:_disconnect()
    if not self.pid then return end
    FFIUtil.terminateSubProcess(self.pid)
    ffi.C.close(self.fd)
    reap(self.pid)
    self.pid, self.fd = nil, nil
end

-- Reads what the child wrote without waiting for more; returns the last whole message.
function BridgeFollow:_receive()
    local size = FFIUtil.getNonBlockingReadSize(self.fd)
    if not size or size == 0 then return nil end
    local bytes = ffi.new("char[?]", size)
    local count = tonumber(ffi.C.read(self.fd, bytes, size))
    if count <= 0 then return nil end
    self.received = self.received .. ffi.string(bytes, count)
    local last
    while #self.received >= 8 do
        local length = tonumber(self.received:sub(1, 8))
        if #self.received < 8 + length then break end
        last = buffer.decode(self.received:sub(9, 8 + length))
        self.received = self.received:sub(9 + length)
    end
    return last
end

-- Starting and stopping

--- Asks BookBridge which book this is and starts following it.
function BridgeFollow:start()
    if self.active then return end
    if not (self.ui.rolling and self.ui.document) then
        self:_say(_("Only EPUBs can follow an audiobook."))
        return
    end
    if not self.abs_id then
        local info = {}
        local book = self.plugin:_lookUpThisBook(info)
        if not (book and book.abs_id) then
            self:_say(info.problem or _("BookBridge doesn't know this book yet. Match it there first."))
            return
        end
        self.abs_id = book.abs_id
    end
    self.gap_told = false
    self:_begin()
end

function BridgeFollow:_begin()
    if not self:_connect() then
        self:_say(_("Could not start following the audiobook."))
        return
    end
    self.active, self.away, self.own_pages, self.mismatches, self.mismatch_at = true, false, 0, 0, nil
    self.state, self.position, self.sentences, self.greeted = "waiting", nil, {}, false
    self.heard_playing, self.asked, self.unmatched = false, false, false
    self.standstill, self.still_since = nil, nil
    -- The match may have been made anew since the last time.
    self.fragments = {}
    self:_noteWhere()
    if not self.view then
        self.ui.view:registerViewModule(self.name, self)
    end
    self.plugin:logInfo("Follow audiobook started for", self.abs_id)
    UIManager:scheduleIn(TICK_SECONDS, self.tick_action)
end

--- Stops following and says why, unless there is nothing to say.
function BridgeFollow:stop(reason)
    UIManager:unschedule(self.tick_action)
    UIManager:unschedule(self.resume_action)
    self.resuming = false
    if not self.active then return end
    self.active = false
    self:_disconnect()
    self:_keepAwake(false)
    self:_mark(nil)
    self.plugin:logInfo("Follow audiobook stopped:", reason or "by the reader")
    if reason then
        self:_say(self.anchor and reason .. "\n\n" .. _("Your place from before following stays saved until you turn a page.") or reason)
    end
end

--- The reader stops it. The page on screen is the narrator's until they turn one, so say so.
function BridgeFollow:stopByReader()
    self:stop()
    self:_whisper(self.anchor and _("Stopped. Turn a page to continue reading from here.") or _("Stopped following the audiobook"))
end

function BridgeFollow:_say(text)
    UIManager:show(InfoMessage:new{ text = text })
end

-- KOReader cuts this off at the edge of the screen: about 55 characters fit.
function BridgeFollow:_whisper(text)
    UIManager:show(Notification:new{ text = text, timeout = 4 })
end

function BridgeFollow:onBridgeSyncGoToNarration()
    if self.active then
        self:returnToNarration()
    else
        self:_whisper(_("Not following an audiobook"))
    end
    return true
end

function BridgeFollow:onBridgeSyncFollowToggle(key)
    self.plugin[key] = not self.plugin[key]
    self.plugin:_saveSettings()
    self:_whisper(T(self.plugin[key] and _("%1: on") or _("%1: off"), self.toggles[key]))
    return true
end

function BridgeFollow:onBridgeSyncFollowLead(seconds)
    self.plugin.follow_lead = seconds
    self.plugin:_saveSettings()
    self:_whisper(self.timingText(seconds))
    return true
end

function BridgeFollow.timingText(seconds)
    if seconds < 0 then return T(_("Timing: %1 s late"), -seconds) end
    return T(_("Timing: %1 s early"), seconds)
end

--- For a gesture: start, or return to the narration, or stop.
function BridgeFollow:onBridgeSyncFollowAudiobook()
    if not self.active then
        Trapper:wrap(function() self:start() end)
    elseif self.away and self:hasNarration() then
        self:returnToNarration()
    else
        self:stopByReader()
    end
    return true
end

--- Whether anybody knows where the narration is.
function BridgeFollow:hasNarration()
    return self.active and self.state ~= "lost" and self.position ~= nil
end

--- The reader asks for the narrated page, so this goes there whether or not anything plays.
function BridgeFollow:returnToNarration()
    if not self:hasNarration() then
        self:_tellStatus()
        return
    end
    self.away, self.own_pages, self.asked = false, 0, true
    self:_keepAwake(self.state == "playing")
    self:_step()
    if self.active and self.unmatched then
        self.gap_told = true
        self:_whisper(self.state == "playing" and _("No matching text yet: the page will follow") or NO_TEXT)
    end
end

-- Where a sentence on the page is in the audiobook, to move the player there by hand

local function clockTime(seconds)
    seconds = math.floor(math.max(seconds, 0) + 0.5)
    return string.format("%d:%02d:%02d", math.floor(seconds / 3600), math.floor(seconds % 3600 / 60), seconds % 60)
end

--- The narrated sentence at a place in the book, or the last one before it in its chapter, and the
-- audiobook's chapters. Without chapters BookBridge gave no answer. Also whether the place lies in a
-- stretch without times that began after that sentence.
function BridgeFollow:_sentenceIn(xpointer)
    local fragment = tonumber(xpointer:match("^/body/DocFragment%[(%d+)%]")) or 1
    local known = self.fragments[fragment]
    if not known then
        -- Not in a child process: each one is a copy of the whole reader, and a Kindle has no room for many.
        local asking = InfoMessage:new{ text = _("Asking BookBridge…"), timeout = 0 }
        UIManager:show(asking)
        UIManager:forceRePaint()
        local ok, _code, answer = self.plugin.api:followSentences(self.abs_id, fragment)
        UIManager:close(asking)
        if not ok or type(answer.sentences) ~= "table" then return nil end
        known = answer
        self.fragments[fragment] = known
    end
    local document, found, following = self.ui.document, nil, nil
    -- 1 when the second place comes after the first.
    local function order(a, b) return document:compareXPointers(a, b) or -1 end
    for _i, sentence in ipairs(known.sentences) do
        if order(sentence[3], xpointer) >= 0 then
            if not found or order(found[3], sentence[3]) > 0 then found = sentence end
        elseif not following or order(sentence[3], following[3]) > 0 then
            following = sentence
        end
    end
    local untimed = found and order(found[4], xpointer) > 0
        and not (following and math.abs(following[1] - found[2]) <= GAP_SECONDS)
    return found, known.chapters or {}, untimed
end

--- Tells the reader when the sentence at a place is narrated, the way a player shows it.
function BridgeFollow:showAudiobookTime(xpointer)
    if not self.active then return end
    local sentence, chapters, untimed
    -- A word typed into the dictionary has no place in the book.
    if type(xpointer) == "string" then
        sentence, chapters, untimed = self:_sentenceIn(xpointer)
        if not chapters then
            self:_say(_("BookBridge did not answer. Try again in a moment."))
            return
        end
    end
    if not sentence then
        self:_say(_("BookBridge has no audiobook time for this place."))
        return
    end
    -- Some players show the plain time, as BookOrbit does, and some divide it by the speed.
    local rate = self.rate and self.rate >= 0.4 and self.rate <= 4 and self.rate or 1
    local fast = math.abs(rate - 1) > 0.01
    local function shown(seconds)
        if not fast then return clockTime(seconds) end
        return T(_("%1 (%2 at %3×)"), clockTime(seconds), clockTime(seconds / rate), string.format("%.3g", rate))
    end
    local at, lines = sentence[1], {}
    if untimed then
        lines[1] = _("BookBridge has no audiobook time for this place. The last sentence before it that has one:")
    end
    -- The times are good to a second or so: a sentence is in the chapter most of it is in.
    local middle = (sentence[1] + sentence[2]) / 2
    for index, chapter in ipairs(chapters) do
        if middle < chapter[2] or index == #chapters then
            if middle >= chapter[1] then
                lines[#lines + 1] = T(_("%1\n%2 into the chapter"),
                    chapter[3] ~= "" and chapter[3] or _("Chapter"), shown(at - chapter[1]))
            end
            break
        end
    end
    lines[#lines + 1] = T(_("%1 from the start of the book"), shown(at))
    if fast then
        lines[#lines + 1] = _("The time in brackets is for players that divide it by the speed.")
    end
    UIManager:show(InfoMessage:new{ text = table.concat(lines, "\n\n") })
end

--- "Audiobook time here" in the dictionary window and the selection menu, while following.
function BridgeFollow:_addTimeButtons()
    local label = _("Audiobook time here")
    local dictionary, highlight = self.ui.dictionary, self.ui.highlight
    if dictionary and dictionary.addToDictButtons then
        dictionary:addToDictButtons({
            id = "bridgesync_follow_time",
            text = label,
            show_func = function() return self.active end,
            callback = function(window)
                local selected = highlight and highlight.selected_text
                if window and window.onClose then window:onClose() end
                self:showAudiobookTime(selected and selected.pos0)
            end,
        })
    end
    if highlight and highlight.addToHighlightDialog then
        highlight:addToHighlightDialog("00_bridgesync_follow_time", function(this)
            return {
                text = label,
                show_in_highlight_dialog_func = function() return self.active end,
                callback = function()
                    local selected = this.selected_text
                    this:onClose()
                    self:showAudiobookTime(selected and selected.pos0)
                end,
            }
        end)
    end
end

-- Following

function BridgeFollow:_tick()
    if not (self.active and self.ui.document) then return end
    local message = self:_receive()
    if message then
        self:_take(message)
    elseif FFIUtil.isSubProcessDone(self.pid) then
        self:_disconnect()
        -- One that dies at once would only die again.
        if clock() - self.connected_at < 10 or not self:_connect() then
            self:stop(_("Lost the connection to BookBridge."))
        end
    end
    if not self.active then return end
    if self.state ~= "lost" and clock() - self.heard_at > SILENCE_SECONDS then
        self.state = "lost"
        self:_keepAwake(false)
    end
    self:_step()
    self:_stayAwake()
    if self.active then
        self:_explainStandstill()
        UIManager:scheduleIn(self.state == "playing" and TICK_SECONDS or IDLE_TICK_SECONDS, self.tick_action)
    end
end

function BridgeFollow:_take(message)
    if message.refused then
        local text = REFUSALS[message.reason]
        if message.refused == 401 then
            text = _("BookBridge refused this device's login.")
        elseif message.refused == 404 then
            text = _("BookBridge can't follow this book. Update BookBridge, or match the book there first.")
        end
        self:stop(text or _("This book can't be followed."))
        return
    end
    self.heard_at = clock()
    self.state, self.position, self.rate, self.at = message.status, message.position, message.rate, message.at
    self.heard_playing = self.heard_playing or self.state == "playing"
    self.source = message.source or self.source
    self.sentences = message.sentences or {}
    self:_keepAwake(self.state == "playing" and not self.away)
    if not self.greeted then
        self.greeted = true
        if self.state ~= "playing" then
            self.standstill = self:_status()
            self:_tellStatus()
        end
    end
end

function BridgeFollow:_tellStatus()
    self.still_since = nil
    self:_whisper(self:statusText())
end

-- Every standstill looks the same on the page, so each is explained once it has lasted. Some
-- books lack text often: that one only the first time.
function BridgeFollow:_explainStandstill()
    local cause = self:_status()
    if cause == "gap" and self.gap_told then cause = nil end
    if cause ~= self.standstill then
        self.standstill, self.still_since = cause, clock()
    elseif cause and self.still_since and (cause == "all_off" or not self.away
            and (cause == "lost" or clock() - self.still_since >= STANDSTILL_SECONDS)) then
        self.gap_told = self.gap_told or cause == "gap"
        self:_tellStatus()
    end
end

-- The audio second being narrated, as far as anybody knows.
function BridgeFollow:_now()
    if not self.position then return nil end
    if self.state ~= "playing" then return self.position end
    return self.position + (clock() - self.at + self.plugin.follow_lead) * self.rate
end

function BridgeFollow:_sentenceAt(position)
    local found
    for _i, sentence in ipairs(self.sentences) do
        if sentence[1] > position then break end
        found = sentence
    end
    if found and position - found[2] <= GAP_SECONDS then return found end
    return nil
end

-- Brings the screen up to date with the narration. True when the narrated page is on it.
function BridgeFollow:_step()
    local here = false
    local position = self.state ~= "lost" and self:_now()
    local sentence = position and self:_sentenceAt(position)
    if sentence and not self:_isInThisCopy(sentence) then
        if self.mismatches >= MAX_MISMATCHES then
            self:stop(WRONG_COPY)
            return
        end
        sentence = nil
    end
    self.unmatched = position and not sentence
    -- Where there is no text a request waits for the next sentence, but only while the audiobook plays
    -- on towards it, and only if the pages don't turn by themselves anyway.
    if not position or self.unmatched and (self.state ~= "playing" or self.plugin.follow_turn_pages) then
        self.asked = false
    end
    if sentence then
        local target = self:_placeToShow(sentence, position)
        here = self:_isOnScreen(target)
        if not here and (self.asked or self:_followsPages()) and self:_mayTurn() then
            self:_turnTo(target)
            here = true
        end
        if here then
            self.asked, self.own_pages = false, 0
            if self.away then
                self.away = false
                self:_keepAwake(self.state == "playing")
            end
        end
    end
    self:_mark(sentence)
    return here
end

-- A position alone is only where the audiobook was left, and after a silence only where it
-- was last heard. A pause after playing is confirmed, with any jump made during it.
function BridgeFollow:_followsPages()
    return self.plugin.follow_turn_pages and not self.away
        and (self.state == "playing" or self.state == "paused" and self.heard_playing)
end

-- Compares lengths, not text: a copy with other text or markup is off at once.
function BridgeFollow:_isInThisCopy(sentence)
    if sentence.checked == nil then
        local document = self.ui.document
        local text = document:isXPointerInDocument(sentence[3]) and document:isXPointerInDocument(sentence[4])
            and document:getTextFromXPointers(sentence[3], sentence[4])
        local count = -1
        if text then
            text = text:gsub("%s+", ""):gsub("\194[\160\173]", "")
            count = select(2, text:gsub("[^\128-\191]", ""))
        end
        sentence.checked = math.abs(count - sentence[5]) <= 2 + sentence[5] / 10
        if sentence.checked then
            self.mismatches, self.mismatch_at = 0, nil
        elseif sentence[3] ~= self.mismatch_at then
            -- BookBridge may send the same sentence again.
            self.mismatches, self.mismatch_at = self.mismatches + 1, sentence[3]
        end
    end
    return sentence.checked
end

function BridgeFollow:_isOnScreen(xpointer)
    local document = self.ui.document
    if self.ui.view.view_mode == "page" then
        local ahead = document:getPageFromXPointer(xpointer) - document:getCurrentPage()
        return ahead >= 0 and ahead < self:_pagesShown()
    end
    local top = document:getScreenPositionFromXPointer(xpointer)
    return top >= 0 and top < self.ui.dimen.h * 0.9
end

function BridgeFollow:_pagesShown()
    local document = self.ui.document
    -- KOReader before 2022 has no two-page mode for EPUBs.
    return document.getVisiblePageNumberCount and document:getVisiblePageNumberCount() or 1
end

-- The part of the sentence that is being read: its start, or, once the narrator has
-- crossed a page break inside it, the start of the next page.
function BridgeFollow:_placeToShow(sentence, position)
    local document = self.ui.document
    if self.ui.view.view_mode ~= "page" then return sentence[3] end
    local first, last = document:getPageFromXPointer(sentence[3]), document:getPageFromXPointer(sentence[4])
    for page = last, first + 1, -1 do
        local page_start = document:getPageXPointer(page)
        local before = page_start and document:getTextFromXPointers(sentence[3], page_start) or ""
        local whole = document:getTextFromXPointers(sentence[3], sentence[4]) or ""
        if #whole > 0 and #before < #whole
                and position >= sentence[1] + (sentence[2] - sentence[1]) * #before / #whole then
            return page_start
        end
    end
    return sentence[3]
end

-- Not under an open menu or dialog, and not while the reader is scrolling or selecting text.
function BridgeFollow:_mayTurn()
    if self.checking then return false end
    local top = UIManager:getTopmostVisibleWidget()
    if top ~= self.ui and not (top and top.toast) then return false end
    return not (self.ui.highlight and self.ui.highlight.hold_pos)
end

-- GotoXPointer, never a relative page turn: turning past the last page that way can mark
-- the book as finished.
function BridgeFollow:_turnTo(xpointer)
    if not self.anchor then self:_protect() end
    self.turning, self.boxes = true, nil
    local ok, err = pcall(self.ui.handleEvent, self.ui, Event:new("GotoXPointer", xpointer))
    self.turning = false
    if not ok then logger.warn("Bridge Sync follow: page turn failed:", err) end
    self:_noteWhere()
end

-- The mark

function BridgeFollow:_mark(sentence)
    -- The boxes are no longer true, and will not be again until the page stops moving.
    if self.checking then return end
    if not (self.plugin.follow_highlight and self.ui.document) then sentence = nil end
    -- Asking for the boxes is slow; they stay right until the sentence or the page changes.
    local shaded = self.plugin.follow_shading
    if self.boxes and sentence and self.marked == sentence[3] and self.boxes.shaded == shaded then return end
    local boxes = { shaded = shaded }
    if sentence then
        for _i, box in ipairs(self.ui.document:getScreenBoxesFromPositions(sentence[3], sentence[4], true)) do
            if box.h > 0 and box.w > 0 and box.y >= 0 and box.y + box.h <= self.ui.dimen.h then
                boxes[#boxes + 1] = box
            end
        end
    end
    -- "fast" takes the screen's dots straight to black or white, so a line comes and goes without
    -- the flash a colour screen gives a shade of grey. Only the lines are refreshed, not the text.
    for _i, list in ipairs({ self.boxes or {}, boxes }) do
        for _j, box in ipairs(list) do
            UIManager:setDirty(self.ui.view.dialog, list.shaded and "ui" or "fast",
                list.shaded and Geom:new{ x = box.x, y = box.y, w = box.w, h = box.h } or self:_line(box))
        end
    end
    self.boxes, self.marked = boxes, sentence and sentence[3]
end

function BridgeFollow:_line(box)
    return Geom:new{ x = box.x, y = box.y + box.h - 1, w = box.w, h = Size.line.thick }
end

function BridgeFollow:paintTo(bb, x, y)
    for _i, box in ipairs(self.boxes or {}) do
        if self.boxes.shaded then
            self.view:drawHighlightRect(bb, x, y, box, "lighten")
        else
            local line = self:_line(box)
            bb:paintRect(line.x, line.y, line.w, line.h, Blitbuffer.COLOR_BLACK)
        end
    end
end

-- ReaderView calls this on every view module.
function BridgeFollow:resetLayout() end

-- Whose page turn was it?

function BridgeFollow:onPageUpdate()
    if self.turning or self.checking or not (self.active or self.anchor) then return end
    self.boxes, self.marked = nil, nil
    self.checking = true
    -- KOReader updates its own idea of the place after this, and after scrolling only at the end.
    local function check()
        if self.ui.document and UIManager.currently_scrolling then
            UIManager:scheduleIn(0.5, check)
            return
        end
        self.checking = false
        if self.ui.document then self:_pageChanged() end
    end
    UIManager:nextTick(check)
end

BridgeFollow.onPosUpdate = BridgeFollow.onPageUpdate

-- KOReader's saved place tells a reader's page turn from a new layout: a new font changes
-- every page number, but only going somewhere changes the place.
function BridgeFollow:_noteWhere()
    self.place, self.page = self.ui.rolling:getLastProgress(), self.ui.document:getCurrentPage()
end

function BridgeFollow:_pageChanged()
    local place, page = self.place, self.page
    self:_noteWhere()
    local turned = self.place ~= place
    local following = self.active and self.plugin.follow_turn_pages
    -- While the audiobook is turning the pages, turning one by hand is looking around.
    if turned and not (following and self.state == "playing") then self:_release() end
    if not self.active then return end
    local was_away = self.away
    if turned then
        self.asked = false
        self.away = was_away or following and self.heard_playing
    end
    local here = self:_step()
    if turned and following and self.active and not here then
        self.own_pages = self.own_pages + (self.page ~= page and 1 or 0)
        if self.own_pages >= OWN_PAGES then
            self:stop()
            self:_release()
            self:_whisper(_("Stopped following: you are reading on your own"))
            return
        elseif self.away and not was_away then
            self:_whisper(_("Page turns paused while you look around"))
        end
    end
    self:_keepAwake(self.active and self.state == "playing" and not self.away)
end

-- Keeping the narrator's pages out of the reader's progress

--- Whether the page on screen was put there by following, so it is nobody's progress.
function BridgeFollow:ownsPage()
    return self.anchor ~= nil
end

function BridgeFollow:_protect()
    -- The reader's place is kept but not sent: the audiobook is playing, and a place that arrives
    -- now would take it back there.
    self.plugin:endSession({ force_queue = true })
    self:_guard({
        xpointer = self.ui.rolling:getLastProgress(),
        percent_finished = self.ui.view.footer and self.ui.view.footer.percent_finished,
    })
end

function BridgeFollow:_guard(anchor)
    self.anchor = anchor
    self:_holdProgressSync()
    local statistics = self.ui.statistics
    if statistics and statistics.onPageUpdate and statistics.insertDB then
        local ok, err = pcall(function()
            statistics:onPageUpdate(false)
            statistics:insertDB()
        end)
        if not ok then logger.warn("Bridge Sync follow: could not save the statistics so far:", err) end
        statistics.onPageUpdate = function() end
    end
end

-- One pass-through wrapper per open book: it holds KOSync back only while the page is not the reader's.
function BridgeFollow:_holdProgressSync()
    local kosync = self.ui.kosync
    if not kosync or self.holding_progress then return end
    self.holding_progress = true
    local push, pull, close = kosync.updateProgress, kosync.getProgress, kosync._onCloseDocument
    kosync.updateProgress = function(k, ensure_networking, interactive, ...)
        if not self.anchor then return push(k, ensure_networking, interactive, ...) end
        if interactive then
            self:_say(_("This page was reached by following the audiobook, so it wasn't sent. Turn a page yourself first."))
        end
    end
    kosync.getProgress = function(k, ensure_networking, interactive, ...)
        if self.anchor and not interactive then return end
        return pull(k, ensure_networking, interactive, ...)
    end
    if close then
        -- Offline it queues the page itself instead of calling updateProgress.
        local function closeDocument(k, ...)
            if not self.anchor then return close(k, ...) end
            k.onResume, k.onSuspend = nil, nil
        end
        kosync._onCloseDocument = closeDocument
        if kosync.onCloseDocument then kosync.onCloseDocument = closeDocument end
    end
end

-- The reader turned a page: what follows is their own reading again.
function BridgeFollow:_release()
    if not self.anchor then return end
    self.anchor = nil
    local statistics = self.ui.statistics
    if statistics and rawget(statistics, "onPageUpdate") then
        statistics.onPageUpdate = nil
        pcall(function()
            statistics.curr_page = self.ui.document:getCurrentPage()
            statistics:resetVolatileStats(os.time())
        end)
    end
    self.plugin:startSession()
end

-- KOReader sends this only when it is about to close the book and open it again at once.
function BridgeFollow:onPreserveCurrentSession()
    self.reloading = true
end

-- Runs after ReaderRolling saved the page on screen.
function BridgeFollow:onSaveSettings()
    if not self.anchor then return end
    if self.reloading then
        self.ui.doc_settings:saveSetting(ANCHOR_KEY, self.anchor)
        return
    end
    self.ui.doc_settings:saveSetting("last_xpointer", self.anchor.xpointer)
    self.ui.doc_settings:saveSetting("percent_finished", self.anchor.percent_finished)
end

-- Not PluginShare.pause_auto_suspend: on a Kindle the autosuspend plugin then reschedules its own
-- check for the same moment over and over once 15 minutes pass without a touch, and the reader
-- freezes. Counting as a touch now and then, the way a page turn does, has no such trap.
function BridgeFollow:_keepAwake(on)
    self.kept_awake = on and true or false
end

function BridgeFollow:_stayAwake()
    if self.kept_awake and clock() - (self.poked_at or 0) >= AWAKE_POKE_SECONDS then
        self.poked_at = clock()
        UIManager.event_hook:execute("InputEvent")
    end
end

-- The device and the book come and go

function BridgeFollow:onReaderReady()
    local before, anchor = reopening, self.ui.doc_settings:readSetting(ANCHOR_KEY)
    reopening = nil
    if not self.ui.rolling then return end
    pcall(self._addTimeButtons, self)
    if anchor then
        self.ui.doc_settings:delSetting(ANCHOR_KEY)
        self:_noteWhere()
        self:_guard(anchor)
    end
    if before and before.file == self.ui.document.file and clock() - before.at < 60 then
        self.abs_id, self.gap_told = before.abs_id, before.gap_told
        self:_begin()
    end
end

function BridgeFollow:onSuspend()
    local following = self.active and not self.away or self.resuming
    self:stop()
    self.asleep_since = following and os.time() or nil
end

function BridgeFollow:onResume()
    local since = self.asleep_since
    self.asleep_since = nil
    if since and os.time() - since <= LONGEST_NAP_SECONDS then
        self.resuming = true
        UIManager:scheduleIn(2, self.resume_action)
    end
end

function BridgeFollow:onCloseDocument()
    if self.reloading and self.active then
        reopening = { file = self.ui.document.file, abs_id = self.abs_id, at = clock(), gap_told = self.gap_told }
    end
    self:stop()
end

function BridgeFollow:onCloseWidget()
    self:stop()
end

-- What keeps the page still, if anything does, and a line about what is going on.
function BridgeFollow:_status()
    if not self.active then return "stopped", _("Not following an audiobook") end
    if self.state == "lost" then return "lost", _("No connection to BookBridge") end
    if not self.greeted then return "connecting", _("Connecting to BookBridge") end
    if not (self.plugin.follow_highlight or self.plugin.follow_turn_pages) then
        return "all_off", _("Sentence mark and page turns are both off")
    end
    if self.state == "paused" then return "paused", T(_("%1 is paused"), self.source or _("The audiobook")) end
    if self.state ~= "playing" then
        -- The player may well be playing: some report only every minute or two.
        return "waiting", T(_("Waiting for %1 to report playback"), self.source or _("the audiobook app"))
    end
    if self.away then return nil, _("Page turns paused while you look around") end
    if self.unmatched then return "gap", NO_TEXT end
    return nil, T(_("Following %1 · %2×"), self.source or _("the audiobook"), string.format("%.3g", self.rate))
end

--- One line about what is going on, for the menu and the messages.
function BridgeFollow:statusText()
    return (select(2, self:_status()))
end

return BridgeFollow
