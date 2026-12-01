--[[--
Sync status and This book: plain-text pages shown in KOReader's TextViewer.

The text builders take plain tables so they can be tested without a UI; show()
loads the widget only when a page opens.
]]

local _ = require("gettext")
local T = require("ffi/util").template

local Pages = {}

-- Job families in the order the status page lists them.
local FAMILIES = {
    { "sync_all", _("Sync now") },
    { "books", _("Books") },
    { "sessions", _("Reading sessions") },
    { "statistics", _("Stats & status") },
    { "annotations", _("Highlights") },
    { "close_annotations", _("Highlights of closed books") },
}

--- "just now", "5 min ago", "3 h ago", or a date.
function Pages.ago(at, now)
    at, now = tonumber(at), tonumber(now) or os.time()
    if not at or at <= 0 then return _("never") end
    local age = math.max(0, now - at)
    if age < 60 then return _("just now") end
    if age < 3600 then return T(_("%1 min ago"), math.floor(age / 60)) end
    if age < 86400 then return T(_("%1 h ago"), math.floor(age / 3600)) end
    return os.date("%b %d", at)
end

--- A 0-1 fraction as "42%" (one decimal under 10%).
function Pages.percent(fraction)
    local value = (tonumber(fraction) or 0) * 100
    if value > 0 and value < 10 then
        return string.format("%.1f%%", value)
    end
    return string.format("%d%%", math.floor(value + 0.5))
end

local function clock(seconds)
    seconds = math.floor(tonumber(seconds) or 0)
    return string.format("%d:%02d:%02d", math.floor(seconds / 3600), math.floor(seconds % 3600 / 60), seconds % 60)
end

--- The Sync status page: a verdict first, then what is waiting and when each part last ran.
-- info: configured, online, current (label), pending_count, waiting_sessions,
-- waiting_highlights, jobs ({family = {at, success, error}}), now.
function Pages.statusText(info)
    local jobs = info.jobs or {}
    local waiting = (info.waiting_sessions or 0) + (info.waiting_highlights or 0)
    local failed
    for _i, family in ipairs(FAMILIES) do
        local job = jobs[family[1]]
        if job and job.success == false and (not failed or (job.at or 0) > (failed.at or 0)) then
            failed = { label = family[2], at = job.at, error = job.error }
        end
    end

    local verdict
    if not info.configured then
        verdict = _("Not set up yet: add your server under Settings → Connection.")
    elseif info.current then
        verdict = T(_("Syncing now: %1."), info.current)
    elseif failed then
        verdict = T(_("%1 failed %2."), failed.label, Pages.ago(failed.at, info.now))
        if failed.error then verdict = verdict .. "\n" .. tostring(failed.error) end
    elseif not info.online and waiting > 0 then
        verdict = T(_("Offline: %1 waiting to send when Wi-Fi is back."), waiting)
    elseif not info.online then
        verdict = _("Offline.")
    elseif waiting > 0 then
        verdict = T(_("%1 waiting to send."), waiting)
    else
        verdict = _("All synced.")
    end

    local lines = { verdict, "" }
    if (info.pending_count or 0) > 0 then
        lines[#lines + 1] = T(_("Queued jobs: %1"), info.pending_count)
    end
    lines[#lines + 1] = T(_("Waiting reading sessions: %1"), info.waiting_sessions or 0)
    lines[#lines + 1] = T(_("Waiting highlights of closed books: %1"), info.waiting_highlights or 0)
    lines[#lines + 1] = ""
    lines[#lines + 1] = _("Last run:")
    for _i, family in ipairs(FAMILIES) do
        local job = jobs[family[1]]
        if job then
            lines[#lines + 1] = T(job.success == false and _("  %1: failed %2") or _("  %1: done %2"),
                family[2], Pages.ago(job.at, info.now))
        end
    end
    return table.concat(lines, "\n")
end

--- The This book sheet. info: device_pct, found, title, positions (from the
-- by-hash endpoint), problem (a message instead of positions), note (a last line), now.
function Pages.bookText(info)
    local lines = {}
    local function finish()
        if info.note then
            lines[#lines + 1] = ""
            lines[#lines + 1] = info.note
        end
        return table.concat(lines, "\n")
    end
    if info.title then lines[#lines + 1] = info.title end
    if info.device_pct then
        lines[#lines + 1] = T(_("This device: %1"), Pages.percent(info.device_pct))
    end
    lines[#lines + 1] = ""
    if info.problem then
        lines[#lines + 1] = info.problem
        return finish()
    end
    if not info.found then
        lines[#lines + 1] = _("BookBridge doesn't know this book yet. It is matched the first time KOReader's Progress Sync sends a position for it.")
        return finish()
    end

    local ahead
    lines[#lines + 1] = _("In BookBridge:")
    for _i, position in ipairs(info.positions or {}) do
        local name = position.audio and T(_("%1 audio"), position.name) or position.name
        local where = Pages.percent(position.pct)
        if position.seconds then where = where .. " (" .. clock(position.seconds) .. ")" end
        lines[#lines + 1] = T(_("  %1: %2 · %3"), name, where, Pages.ago(position.updated_at, info.now))
        if info.device_pct and (tonumber(position.pct) or 0) > info.device_pct + 0.01
            and (not ahead or position.pct > ahead.pct) then
            ahead = { name = name, pct = position.pct }
        end
    end
    if #(info.positions or {}) == 0 then
        lines[#lines + 1] = _("  No positions yet.")
    end
    if ahead then
        lines[#lines + 1] = ""
        lines[#lines + 1] = T(_("%1 is ahead of this device (%2)."), ahead.name, Pages.percent(ahead.pct))
    end
    lines[#lines + 1] = ""
    lines[#lines + 1] = _("Positions move through KOReader's Progress Sync.")
    return finish()
end

-- Title, then the line for a problem or a recap that isn't ready; nil when it is ready.
local function recapHeader(view, lines)
    if view.title then
        lines[#lines + 1] = view.title
        lines[#lines + 1] = ""
    end
    local state = view.state
    if view.problem then return view.problem end
    if state == "off" or state == "unavailable" or state == nil then
        return _("Story so far isn't available for this book right now.")
    end
    if state == "not_started" then return _("Nothing to recap yet: read a little first.") end
    if (tonumber(view.through) or 0) > 0 then
        lines[#lines + 1] = T(_("Up to %1 of the book"), Pages.percent(view.through))
        lines[#lines + 1] = ""
    end
end

--- The Story so far page. view: the recap endpoint's answer (state, recap, through,
-- building, characters), or problem; plus title.
function Pages.recapText(view)
    local lines = {}
    local notice = recapHeader(view, lines)
    if notice then
        lines[#lines + 1] = notice
    elseif not view.recap or view.recap == "" then
        lines[#lines + 1] = Pages.waitingText(view)
    else
        lines[#lines + 1] = view.recap
        if view.state == "building" then
            lines[#lines + 1] = ""
            lines[#lines + 1] = view.building and _("The next part is being written, check back in a minute.")
                or _("The next part isn't being written right now. Check back later.")
        end
    end
    return table.concat(lines, "\n")
end

--- What to say while a part is missing: written now, or stalled (another book first, or a retry later).
function Pages.waitingText(view)
    if view.building then return _("Being written, check back in a minute.") end
    return _("Not being written right now. Check back later.")
end

--- The Characters page: one short block per person, a blank line between them.
function Pages.charactersText(view)
    local lines = {}
    local notice = recapHeader(view, lines)
    local characters = view.characters or {}
    if notice then
        lines[#lines + 1] = notice
    elseif #characters == 0 then
        lines[#lines + 1] = view.state == "building" and Pages.waitingText(view) or _("No characters yet.")
    end
    if not notice then
        for i, person in ipairs(characters) do
            if i > 1 then lines[#lines + 1] = "" end
            local name = tostring(person.name or "")
            if person.role and person.role ~= "" then name = name .. " (" .. person.role .. ")" end
            lines[#lines + 1] = name
            if person.description and person.description ~= "" then lines[#lines + 1] = person.description end
            if type(person.connections) == "table" and #person.connections > 0 then
                lines[#lines + 1] = table.concat(person.connections, " · ")
            end
        end
    end
    return table.concat(lines, "\n")
end

--- Show a page. rows: { { {text, callback}, ... }, ... }; every button closes the page first.
function Pages.show(title, text, rows)
    local TextViewer = require("ui/widget/textviewer")
    local UIManager = require("ui/uimanager")
    local viewer
    local buttons = {}
    for _i, row in ipairs(rows or {}) do
        local buttons_row = {}
        for _j, button in ipairs(row) do
            buttons_row[#buttons_row + 1] = {
                text = button[1],
                callback = function()
                    UIManager:close(viewer)
                    if button[2] then button[2]() end
                end,
            }
        end
        buttons[#buttons + 1] = buttons_row
    end
    viewer = TextViewer:new{ title = title, text = text, buttons_table = buttons }
    UIManager:show(viewer)
    return viewer
end

return Pages
