--[[--
Bridge Sync's KOReader menu: Sync now, Sync status, and Settings in groups.

Every item says what it does on long-press (help_text). Setting keys are the
ones main.lua has always saved; only the labels and the grouping live here.
]]

local APIClient = require("bridge_api_client")
local BridgeSweep = require("bridge_sweep")
local BridgeSyncCoordinator = require("bridge_sync_coordinator")
local NetworkMgr = require("ui/network/manager")
local Trapper = require("ui/trapper")
local _ = require("gettext")
local T = require("ffi/util").template

local BridgeMenu = {}

local POSITIONS_NOTE = _("Reading positions are not part of this: KOReader's Progress Sync sends and fetches them.")

local function toggle(plugin, key, text, help_text, enabled_func)
    return {
        text = text,
        help_text = help_text,
        keep_menu_open = true,
        enabled_func = enabled_func,
        checked_func = function() return plugin[key] end,
        callback = function(touchmenu_instance)
            plugin[key] = not plugin[key]
            plugin:_saveSettings()
            plugin:_refreshMenu(touchmenu_instance)
        end,
    }
end

local function prompt(plugin, title, current, hint, setter, is_password, is_connection)
    return function(touchmenu_instance)
        plugin:_promptForSetting(title, current(), hint, function(value)
            setter(value)
            plugin:_saveSettings()
        end, is_password, function()
            plugin:_refreshMenu(touchmenu_instance)
            if is_connection then
                plugin:_maybeAskLibraryChoice()
            end
        end)
    end
end

local function connectionItems(plugin)
    return {
        {
            text_func = function()
                return T(_("Server: %1"), plugin.server_url ~= "" and plugin.server_url or _("not set"))
            end,
            help_text = _("Your BookBridge address, the same one KOReader's Progress Sync uses (port 5758)."),
            keep_menu_open = true,
            callback = prompt(plugin, _("BookBridge server"), function() return plugin.server_url end,
                _("Enter BookBridge address"),
                function(value) plugin.server_url = APIClient.normalizeServerUrl(value) end, nil, true),
        },
        {
            text_func = function()
                return T(_("Username: %1"), plugin.username ~= "" and plugin.username or _("not set"))
            end,
            help_text = _("Your KOSync username in BookBridge."),
            keep_menu_open = true,
            callback = prompt(plugin, _("Username"), function() return plugin.username end,
                _("Enter KOSync username"),
                function(value) plugin.username = value end, nil, true),
        },
        {
            text_func = function()
                return plugin.key ~= "" and _("Key: set") or _("Key: not set")
            end,
            help_text = _("Your KOSync key (password) in BookBridge."),
            keep_menu_open = true,
            callback = prompt(plugin, _("Key"), function() return plugin.key end,
                _("Enter KOSync key"),
                function(value) plugin.key = value end, true, true),
            separator = true,
        },
        {
            text = _("Test connection"),
            help_text = _("Signs in to BookBridge with the details above and says whether it worked."),
            callback = function()
                Trapper:wrap(function() plugin:testConnection() end)
            end,
        },
    }
end

local function libraryItems(plugin)
    local function library_on() return plugin.library_sync_enabled end
    local function automatic_on() return plugin.library_sync_enabled and not plugin.manual_only end
    local get_books = toggle(plugin, "library_sync_enabled", _("Get books from BookBridge"),
        _("Downloads the books BookBridge sends to this device into the managed folder, renames and moves them when they change, and updates their collections. Turn it off if you get books another way (another plugin, USB): reading sessions, stats and highlights keep syncing.")
            .. "\n\n" .. POSITIONS_NOTE)
    local flip = get_books.callback
    get_books.callback = function(touchmenu_instance)
        plugin.library_choice_asked = true
        flip(touchmenu_instance)
    end
    return {
        get_books,
        toggle(plugin, "auto_sync_on_resume", _("Download when the device wakes"),
            _("Checks BookBridge for new or changed books after the device wakes, once the wake delay has passed."),
            automatic_on),
        toggle(plugin, "auto_sync_on_network", _("Download when Wi-Fi connects"),
            _("Checks BookBridge for new or changed books when Wi-Fi connects."),
            automatic_on),
        toggle(plugin, "auto_sync_on_close", _("Download after closing a book"),
            _("Checks BookBridge for new or changed books a few seconds after you close a book."),
            automatic_on),
        toggle(plugin, "manual_only", _("Only when I tap Sync now"),
            _("Never checks for books on its own; the three options above are ignored. Sync now still gets books."),
            library_on),
        toggle(plugin, "do_not_sync_while_book_open", _("Wait until no book is open"),
            _("Holds automatic book downloads until you close the book you are reading."),
            library_on),
        toggle(plugin, "delete_removed_books", _("Delete books removed from BookBridge"),
            _("Deletes a book from the managed folder when BookBridge no longer sends it. Off: the file stays on the device."),
            library_on),
        {
            text_func = function()
                return T(_("Max downloads per sync: %1"),
                    plugin.max_downloads_per_sync == 0 and _("unlimited") or plugin.max_downloads_per_sync)
            end,
            help_text = _("How many books one sync downloads at most. The rest come with the next sync. 0 means no limit."),
            keep_menu_open = true,
            enabled_func = library_on,
            callback = prompt(plugin, _("Max downloads per sync"),
                function() return tostring(plugin.max_downloads_per_sync) end,
                _("Enter max downloads (0 = unlimited)"),
                function(value)
                    local n = tonumber(value)
                    plugin.max_downloads_per_sync = (n and n > 0) and math.floor(n) or 0
                end),
        },
        {
            text_func = function()
                return T(_("Managed folder: %1"), plugin.download_dir)
            end,
            help_text = _("Where books from BookBridge are saved. Books outside this folder are never touched."),
            keep_menu_open = true,
            enabled_func = library_on,
            callback = function(touchmenu_instance)
                plugin:_showManagedFolderChooser(touchmenu_instance)
            end,
            separator = true,
        },
        {
            text = _("Sync library now"),
            help_text = _("Gets new and changed books from BookBridge now, and nothing else."),
            enabled_func = library_on,
            callback = function() plugin:onBridgeSyncSyncBooks() end,
        },
    }
end

local function statsItems(plugin)
    return {
        toggle(plugin, "session_tracking_enabled", _("Track reading sessions"),
            _("Records when you read, for how long and how far, and sends it to BookBridge for your reading stats.")),
        toggle(plugin, "auto_sync_stats", _("Send stats automatically"),
            _("When the device wakes or Wi-Fi connects, after you close a book, and with Sync now: sends KOReader's reading statistics, swaps finished/reading status and reading history with your other devices, and then syncs highlights. At most every 5 minutes."),
            function() return plugin.session_tracking_enabled end),
        {
            text_func = function()
                return T(_("Waiting sessions: %1"), #plugin.pending_sessions)
            end,
            help_text = _("Reading sessions recorded here and not yet sent. Tap to send them now."),
            enabled_func = function() return #plugin.pending_sessions > 0 end,
            callback = function()
                if not NetworkMgr:isConnected() then
                    plugin:_showMessage(_("No network connection"), 2)
                    return
                end
                plugin:_submitSyncJob(
                    "sessions", _("Reading session upload"), "manual",
                    BridgeSyncCoordinator.PRIORITY.manual, false,
                    function()
                        local pending_count = #plugin.pending_sessions
                        local ok = plugin:_uploadSessions()
                        if ok then plugin:_showMessage(T(_("Uploaded %1 session(s)"), pending_count), 2) end
                        return ok
                    end
                )
            end,
            separator = true,
        },
        {
            text = _("Sync stats now"),
            help_text = _("Sends reading statistics and swaps reading status and history now."),
            callback = function() plugin:onBridgeSyncSyncStats() end,
        },
    }
end

local function highlightItems(plugin)
    local function highlights_on() return plugin.annotation_sync_enabled end
    return {
        toggle(plugin, "annotation_sync_enabled", _("Sync highlights & notes"),
            _("Swaps highlights and notes with your other devices and BookOrbit's web reader: a book's highlights are sent when you close it, everything else after each stats sync.")),
        {
            text = _("Sync highlights now"),
            help_text = _("Swaps highlights and notes for your books now."),
            enabled_func = highlights_on,
            callback = function() plugin:onBridgeSyncSyncAnnotations() end,
        },
        {
            text_func = function()
                return BridgeSweep.isRunning() and _("Stop highlight sweep") or _("Sweep all highlights")
            end,
            help_text = _("Goes through every book on the device, in the background, and sends highlights that never reached BookBridge."),
            keep_menu_open = true,
            enabled_func = highlights_on,
            callback = function(touchmenu_instance)
                if BridgeSweep.isRunning() then
                    BridgeSweep.cancel()
                    plugin:_showMessage(_("Cancelling highlight sweep…"), 2)
                else
                    plugin:startAnnotationSweep()
                end
                plugin:_refreshMenu(touchmenu_instance)
            end,
        },
    }
end

local function advancedItems(plugin)
    return {
        {
            text_func = function()
                return T(_("Wake sync delay: %1 s"), plugin.wake_sync_delay_seconds)
            end,
            help_text = _("How long to wait after the device wakes before syncing, so Wi-Fi has time to connect. At least 5 seconds."),
            keep_menu_open = true,
            callback = prompt(plugin, _("Wake sync delay"),
                function() return tostring(plugin.wake_sync_delay_seconds) end,
                _("Enter delay in seconds"),
                function(value)
                    local delay = tonumber(value)
                    if delay and delay >= 5 then
                        plugin.wake_sync_delay_seconds = math.floor(delay)
                    else
                        plugin:_showMessage(_("Wake Sync Delay must be at least 5 seconds"), 3)
                    end
                end),
        },
    }
end

local function aboutItems(plugin)
    return {
        {
            text_func = function()
                return T(_("Version %1"), plugin:_pluginVersion())
            end,
            help_text = _("The Bridge Sync version on this device."),
            keep_menu_open = true,
            callback = function() end,
        },
        toggle(plugin, "notify_update_on_wake", _("Tell me about updates on wake"),
            _("When the device wakes or Wi-Fi connects, at most once an hour, asks BookBridge for a newer Bridge Sync and offers to install it. Each new version is offered once; Check for update still works any time.")),
        {
            text_func = function()
                local latest = plugin:_getStateScalar("plugin_update_latest_version")
                if latest then
                    return T(_("Check for update (latest: %1)"), tostring(latest))
                end
                return _("Check for update")
            end,
            help_text = _("Asks BookBridge for a newer Bridge Sync and offers to install it. It also checks quietly on its own once a day, or hourly at most with Tell me about updates on wake."),
            callback = function()
                plugin:_submitSyncJob(
                    "plugin_update", _("Plugin update check"), "manual",
                    BridgeSyncCoordinator.PRIORITY.manual, false,
                    function() return plugin:checkForPluginUpdate(false) end
                )
            end,
        },
    }
end

local function settingsItems(plugin)
    return {
        toggle(plugin, "is_enabled", _("Bridge Sync on"),
            _("Off: Bridge Sync does nothing on its own. No reading sessions are recorded, nothing is sent when the device wakes or a book closes, and highlights don't sync.")),
        {
            text = _("Connection"),
            help_text = _("Server, username, key and a connection test."),
            sub_item_table = connectionItems(plugin),
        },
        {
            text_func = function()
                return T(_("Library: %1"), plugin.library_sync_enabled and _("on") or _("off"))
            end,
            help_text = _("Getting books from BookBridge onto this device."),
            sub_item_table = libraryItems(plugin),
        },
        {
            text = _("Reading stats & status"),
            help_text = _("Reading sessions, KOReader statistics, finished/reading status and reading history."),
            sub_item_table = statsItems(plugin),
        },
        {
            text_func = function()
                return T(_("Highlights: %1"), plugin.annotation_sync_enabled and _("on") or _("off"))
            end,
            help_text = _("Highlights and notes across your devices and BookOrbit's web reader."),
            sub_item_table = highlightItems(plugin),
        },
        {
            text = _("Advanced"),
            help_text = _("Timing settings."),
            sub_item_table = advancedItems(plugin),
        },
        {
            text = _("About & updates"),
            help_text = _("Version and plugin updates."),
            sub_item_table = aboutItems(plugin),
        },
    }
end

local function followItems(plugin)
    local follow = plugin.follow
    -- `shading` is nil for no mark at all.
    local function mark(text, help_text, shading)
        return {
            text = text,
            help_text = help_text,
            radio = true,
            keep_menu_open = true,
            checked_func = function()
                return plugin.follow_highlight == (shading ~= nil) and (shading == nil or plugin.follow_shading == shading)
            end,
            callback = function(touchmenu_instance)
                plugin.follow_highlight = shading ~= nil
                if shading ~= nil then plugin.follow_shading = shading end
                plugin:_saveSettings()
                plugin:_refreshMenu(touchmenu_instance)
            end,
        }
    end
    local marks = {
        mark(_("Off"), _("Only the pages turn.")),
        mark(_("Underline"), _("A line under the sentence. Best for most e-ink screens."), false),
        mark(_("Shading"), _("A grey background. A colour screen may flash at every sentence."), true),
    }
    return {
        {
            text_func = function() return follow:statusText() end,
            help_text = _("What following is doing right now. Tap to update it."),
            keep_menu_open = true,
            callback = function(touchmenu_instance) plugin:_refreshMenu(touchmenu_instance) end,
            separator = true,
        },
        {
            text_func = function() return follow.active and _("Stop following") or _("Start following") end,
            help_text = _("Marks the sentence the audiobook is reading and turns the pages with it, while your audiobook app plays. Needs a book BookBridge has matched to its audiobook, and Wi-Fi. The pages turned this way are not saved or sent as your reading position."),
            callback = function()
                if follow.active then follow:stopByReader() else Trapper:wrap(function() follow:start() end) end
            end,
        },
        {
            text = _("Go to the narration"),
            help_text = _("Opens the page the audiobook is at, also while it isn't playing. Turning pages yourself pauses the automatic page turns; this continues them. Where no text matches, the page opens at the next sentence that does, if the audiobook plays on."),
            enabled_func = function() return follow:hasNarration() end,
            callback = function() follow:returnToNarration() end,
            separator = true,
        },
        {
            text_func = function()
                for _i, choice in ipairs(marks) do
                    if choice.checked_func() then return T(_("Sentence mark: %1"), choice.text) end
                end
            end,
            help_text = _("How the sentence being read is marked. The marks are not saved as highlights."),
            sub_item_table = marks,
        },
        toggle(plugin, "follow_turn_pages", follow.toggles.follow_turn_pages,
            _("Off: the sentence is marked while it is on the page you have open.")),
        {
            text_func = function() return follow.timingText(plugin.follow_lead) end,
            help_text = _("How far ahead of the audiobook the mark and the page turns run. Raise it if they come late, for example with a slow screen; a negative number makes them later, for example for headphones with a delay."),
            keep_menu_open = true,
            callback = prompt(plugin, _("Seconds early (below 0: late)"), function() return tostring(plugin.follow_lead) end,
                _("Between -5 and 5"),
                function(value) plugin.follow_lead = math.max(-5, math.min(5, tonumber(value) or 0.3)) end),
        },
    }
end

--- The "Bridge Sync" entry for KOReader's Tools menu.
function BridgeMenu.build(plugin)
    local items = {
        {
            text = _("Sync now"),
            help_text = _("Syncs everything that is switched on: books (if Get books from BookBridge is on), waiting reading sessions, stats and status, then highlights.")
                .. "\n\n" .. POSITIONS_NOTE,
            callback = function() plugin:onBridgeSyncSyncAll() end,
        },
    }
    -- Only while reading: the file browser's book popup belongs to Bookshelf.
    if plugin.ui and plugin.ui.document then
        items[#items + 1] = {
            text = _("This book"),
            help_text = _("Where this device is in the book next to each reading app BookBridge syncs it with, with buttons to send this position or get BookBridge's."),
            callback = function() plugin:onBridgeSyncThisBook() end,
        }
        if plugin.follow and plugin.ui.rolling then
            items[#items + 1] = {
                text = _("Follow audiobook"),
                help_text = _("Follow the audiobook you are listening to in this book."),
                sub_item_table = followItems(plugin),
            }
        end
    end
    items[#items + 1] = {
        text_func = function()
            local status = plugin.sync_coordinator:status()
            if status.current then
                return T(_("Sync status: %1 (%2 queued)"), status.current.label, status.pending_count)
            end
            return T(_("Sync status: idle (%1 queued)"), status.pending_count)
        end,
        help_text = _("Whether everything is synced, what is waiting to send, and when each part last ran."),
        callback = function() plugin:showSyncStatus() end,
        separator = true,
    }
    items[#items + 1] = {
        text = _("Settings"),
        help_text = _("Connection, library, stats, highlights and updates."),
        sub_item_table = settingsItems(plugin),
    }
    return {
        text = _("Bridge Sync"),
        sorting_hint = "tools",
        sub_item_table = items,
    }
end

return BridgeMenu
