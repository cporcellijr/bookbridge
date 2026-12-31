local plugin_dir = assert(arg[1], "plugin directory argument required")
local settings_dir = assert(arg[2], "settings directory argument required")
package.path = plugin_dir .. "/?.lua;" .. package.path

local function preload(name, factory)
    package.preload[name] = factory
end

local function empty_module()
    return {}
end

preload("ui/widget/confirmbox", empty_module)
preload("ui/widget/infomessage", empty_module)
preload("ui/widget/inputdialog", empty_module)
preload("ui/network/manager", function()
    return {
        isConnected = function() return true end,
    }
end)
preload("ui/trapper", empty_module)
preload("bit", empty_module)

local dns_lookups = {}
preload("socket", function()
    return {
        dns = {
            toip = function(host)
                dns_lookups[#dns_lookups + 1] = host
                return nil
            end,
        },
    }
end)

preload("gettext", function()
    return function(value) return value end
end)

preload("datastorage", function()
    return {
        getSettingsDir = function() return settings_dir end,
    }
end)

preload("dispatcher", function()
    return {
        registerAction = function() end,
    }
end)

local init_scheduled = {}
local init_unscheduled = {}
preload("ui/uimanager", function()
    return {
        scheduleIn = function(_, _, callback) init_scheduled[#init_scheduled + 1] = callback end,
        unschedule = function(_, callback) init_unscheduled[#init_unscheduled + 1] = callback end,
    }
end)

preload("ui/widget/container/widgetcontainer", function()
    local WidgetContainer = {}
    function WidgetContainer:extend(definition)
        definition.__index = definition
        function definition:new(instance)
            return setmetatable(instance or {}, self)
        end
        return definition
    end
    return WidgetContainer
end)

preload("logger", function()
    return {
        info = function() end,
        warn = function() end,
        err = function() end,
    }
end)

preload("libs/libkoreader-lfs", function()
    return {
        attributes = function(path, attribute)
            if path == "/mnt/onboard" and attribute == "mode" then
                return "directory"
            end
            if attribute == "size" then
                local handle = io.open(path, "rb")
                if handle then
                    local size = handle:seek("end")
                    handle:close()
                    return size
                end
            end
            -- Real lfs.attributes reports failure as nil + message + errno. A
            -- bare nil here hid the 0.6.3 fresh-install crash: with no log file
            -- yet, tonumber(lfs.attributes(path, "size")) expanded those extra
            -- returns into tonumber's base argument and killed init().
            return nil, path .. ": No such file or directory", 2
        end,
    }
end)

preload("ffi/sha2", function()
    return {
        md5 = function(value) return value end,
        sha256 = function() return string.rep("a", 64) end,
    }
end)

preload("ffi/util", function()
    return {
        template = function(value, ...)
            local args = { ... }
            return tostring(value):gsub("%%(%d+)", function(index)
                return tostring(args[tonumber(index)] or "")
            end)
        end,
    }
end)

preload("string.buffer", function()
    return {
        encode = function(value) return value end,
        decode = function(value) return value end,
    }
end)

preload("json", function()
    return {
        encode = function() return "{}" end,
        decode = function(value)
            if value == "__partial_session_response__" then
                return {
                    accepted = 1,
                    rejected = 1,
                    results = {
                        { index = 1, session_id = "session-accepted", accepted = true },
                        { index = 2, session_id = "session-rejected", accepted = false,
                            reason = "book_not_found" },
                    },
                }
            end
            return {}
        end,
    }
end)

preload("luasettings", function()
    local Settings = {}
    Settings.__index = Settings
    function Settings:readSetting()
        return nil
    end
    function Settings:saveSetting(key, value)
        self.data[key] = value
    end
    function Settings:flush() end

    return {
        open = function()
            return setmetatable({ data = {} }, Settings)
        end,
    }
end)

local uploaded_log_payloads = {}

preload("bridge_api_client", function()
    local APIClient = {}
    function APIClient:new()
        return setmetatable({}, { __index = self })
    end
    function APIClient.normalizeServerUrl(value)
        return tostring(value or "")
    end
    function APIClient:init(server_url, username, key, log_callback)
        self.server_url = server_url
        self.username = username
        self.key = key
        self.log_callback = log_callback
    end
    function APIClient:uploadSessions()
        return true, 200, ""
    end
    function APIClient:uploadClientLogs(payload)
        uploaded_log_payloads[#uploaded_log_payloads + 1] = payload
        return true, 200, ""
    end
    return APIClient
end)

local sqlite_values = {
    server_url = "http://bridge:5758",
    username = "reader",
    key = "secret",
}

preload("bridge_sqlite_state", function()
    local BridgeSqliteState = {}
    function BridgeSqliteState:new()
        return setmetatable({}, { __index = self })
    end
    function BridgeSqliteState:is_available()
        return true
    end
    function BridgeSqliteState:init()
        return true
    end
    function BridgeSqliteState:get_setting(key, default)
        if key == "migration_done" then
            return true
        end
        if sqlite_values[key] ~= nil then
            return sqlite_values[key]
        end
        return default
    end
    function BridgeSqliteState:set_setting(key, value)
        sqlite_values[key] = value
        return true
    end
    function BridgeSqliteState:prune_uploaded_sessions()
        return true
    end
    function BridgeSqliteState:get_pending_sessions()
        return {}
    end
    function BridgeSqliteState:get_managed_paths()
        return {}
    end
    return BridgeSqliteState
end)

preload("bridge_sync_coordinator", function()
    local Coordinator = {}
    function Coordinator:new()
        return setmetatable({}, { __index = self })
    end
    return Coordinator
end)

local annotation_exchange_ok = true
preload("bridge_annotations", function()
    return {
        resolveBookHash = function() return string.rep("a", 32) end,
        collectBookByFile = function() return nil end,
        exchangeBooks = function()
            if annotation_exchange_ok then
                return { uploaded = 1, applied = 0, deleted = 0 }
            end
            return nil, "offline"
        end,
    }
end)
preload("bridge_sweep", empty_module)
-- Stubbed like its siblings: the real module pulls in docsettings, which this
-- init harness deliberately does not provide. Its own behavior is covered by
-- tests/lua/test_bridge_book_status.lua.
preload("bridge_book_status", empty_module)
preload("bridge_read_history", empty_module)
preload("ui/event", function() return { new = function(_, name) return { name = name } end } end)
preload("bridge_stats_batches", empty_module)
preload("bridge_version", empty_module)
preload("bridge_sessions", empty_module)

local metadata_events = {}
local metadata_purge_hook
preload("docsettings", function()
    return {
        open = function(_, path)
            metadata_events[#metadata_events + 1] = { "open", path }
            return { purge = function()
                metadata_events[#metadata_events + 1] = { "purge", path }
                if metadata_purge_hook then metadata_purge_hook(path) end
            end }
        end,
        updateLocation = function(source, target)
            metadata_events[#metadata_events + 1] = { "move", source, target }
        end,
    }
end)

local follow_toggles = { follow_highlight = "Mark", follow_shading = "Shade", follow_turn_pages = "Turn" }
preload("bridge_follow", function() return { toggles = follow_toggles, new = function() return nil end } end)
local BridgeSync = require("main")
do
    local existing_paths = {
        [settings_dir .. "/statistics.sqlite"] = true,
        [settings_dir .. "/statistics.sqlite3"] = true,
    }
    local probe = {
        _fileExists = function(_, path)
            return existing_paths[path] == true
        end,
    }
    assert(BridgeSync._findStatisticsDbPath(probe) == settings_dir .. "/statistics.sqlite3",
        "statistics.sqlite3 must take precedence when both statistics databases exist")
    existing_paths[settings_dir .. "/statistics.sqlite3"] = nil
    assert(BridgeSync._findStatisticsDbPath(probe) == settings_dir .. "/statistics.sqlite",
        "statistics.sqlite must remain available as a fallback")
end
do
    local BookStatus = require("bridge_book_status")
    local original_collect = BookStatus.collect
    local original_apply = BookStatus.apply
    local collected = {}
    local uploads, pulls = 0, 0
    BookStatus.collect = function() return collected end
    BookStatus.apply = function() return { applied = 0, unchanged = 0, deferred = 0, errors = 0 } end
    local sync = BridgeSync:new{
        api = {
            uploadBookStatus = function(_, payload)
                uploads = uploads + 1
                assert(payload.books == collected,
                    "status sync must upload the collected statuses")
                return true, { accepted = #payload.books }
            end,
            getMergedBookStatus = function()
                pulls = pulls + 1
                return true, { books = {} }
            end,
        },
        _currentDeviceIdentity = function() return "reader", "device-1" end,
        _buildHashIndex = function() return {} end,
        _currentDocumentPath = function() return nil end,
    }
    local result = sync:_runBookStatusSync()
    assert(not result.err and uploads == 1 and pulls == 1,
        "an empty local status upload must still pull merged statuses: "
            .. tostring(result.err) .. " (uploads=" .. uploads .. ", pulls=" .. pulls .. ")")

    collected = { { md5 = "abc", status = "reading", modified = "2026-10-14" } }
    result = sync:_runBookStatusSync()
    assert(not result.err and result.uploaded == 1 and uploads == 2 and pulls == 2,
        "a populated local status upload must still complete the merged pull")
    BookStatus.collect = original_collect
    BookStatus.apply = original_apply
end
local extracted_paths = {}
local fake_archiver = {
    Reader = {
        new = function()
            local entries = {
                { path = "bridgesync.koplugin/_meta.lua" },
                { path = "bridgesync.koplugin/main.lua" },
            }
            return {
                open = function() return true end,
                close = function() end,
                iterate = function()
                    local index = 0
                    return function()
                        index = index + 1
                        return entries[index]
                    end
                end,
                extractToPath = function(_, _, target)
                    extracted_paths[#extracted_paths + 1] = target
                    return true
                end,
            }
        end,
    },
}
assert(BridgeSync._extractWithArchiver(fake_archiver, "update.zip", "/stage"))
assert(extracted_paths[1] == "/stage/bridgesync.koplugin/_meta.lua",
    "current KOReader archiver must extract entries into staging")

-- A failed entry must fail the whole extraction. Returning success on a partial
-- tree let _installPluginZip stage a plugin missing modules other than
-- _meta.lua/main.lua and rename it over the backup, bricking the plugin.
local partial_archiver = {
    Reader = {
        new = function()
            local entries = {
                { path = "bridgesync.koplugin/_meta.lua" },
                { path = "bridgesync.koplugin/main.lua" },
                { path = "bridgesync.koplugin/bridge_annotations.lua" },
            }
            return {
                err = nil,
                open = function() return true end,
                close = function() end,
                iterate = function()
                    local index = 0
                    return function()
                        index = index + 1
                        return entries[index]
                    end
                end,
                -- Third entry fails and, as some archiver builds do, sets no err.
                extractToPath = function(_, path)
                    return path ~= "bridgesync.koplugin/bridge_annotations.lua"
                end,
            }
        end,
    },
}
local partial_ok, partial_err = BridgeSync._extractWithArchiver(
    partial_archiver, "update.zip", "/stage")
assert(not partial_ok, "a failed entry must not report extraction success")
assert(type(partial_err) == "string" and partial_err:find("bridge_annotations", 1, true),
    "the failure must name the entry that could not be extracted")

local archive_path = settings_dir .. "/bridgesync-update-test.zip"
local archive = assert(io.open(archive_path, "wb"))
archive:write("plugin archive")
archive:close()
assert(BridgeSync._verifyPluginArchive(archive_path, string.rep("a", 64)),
    "matching update checksums must pass")
local digest_ok, digest_err = BridgeSync._verifyPluginArchive(archive_path, string.rep("b", 64))
assert(not digest_ok and digest_err:find("checksum mismatch", 1, true),
    "mismatched update checksums must fail closed")
os.remove(archive_path)

local metadata_path = settings_dir .. "/bridgesync-update-meta.lua"
local metadata = assert(io.open(metadata_path, "wb"))
metadata:write('return { name = "bridgesync", version = "0.6.3" }')
metadata:close()
assert(BridgeSync._validatePluginMetadata(metadata_path, "0.6.3"),
    "matching staged BridgeSync metadata must pass")
local metadata_ok, metadata_err = BridgeSync._validatePluginMetadata(metadata_path, "9.9.9")
assert(not metadata_ok and metadata_err:find("does not match", 1, true),
    "a staged plugin with the wrong version must fail closed")
metadata = assert(io.open(metadata_path, "wb"))
metadata:write('return { fullname = "Bridge Sync", name = "other", version = "0.6.3" }')
metadata:close()
metadata_ok, metadata_err = BridgeSync._validatePluginMetadata(metadata_path, "0.6.3")
assert(not metadata_ok and metadata_err:find("not BridgeSync", 1, true),
    "a staged package with the wrong identity must fail closed")
os.remove(metadata_path)

local bridge = BridgeSync:new({
    path = plugin_dir,
    ui = {
        menu = {
            registerToMainMenu = function() end,
        },
    },
})

local ok, init_error = pcall(bridge.init, bridge)
assert(ok, "BridgeSync init failed: " .. tostring(init_error))
assert(bridge.log_path == settings_dir .. "/bridge_sync.log",
    "BridgeSync must initialize log_path before startup logging")

-- A fresh install has no stored annotation_sync_enabled. The settings-version
-- stamp used to sit inside the else-branch of that check, so it was written
-- only for installs that already had the key - never on a first run, leaving
-- every fresh device at settings_version 0 for the first schema migration.
assert(type(sqlite_values.settings_version) == "number"
        and sqlite_values.settings_version >= 1,
    "a fresh install must persist the settings schema version during init")

bridge.server_url = "http://192.168.88.200:5758"
local network_ok, network_err = bridge:_preflightNetwork()
assert(network_ok, tostring(network_err))
-- #521: "DNS lookup failed for http://device.tailscaleID.ts.net:8080" although KOReader's
-- own progress sync reached the same address. The stubbed resolver always fails.
bridge.server_url = "http://device.tailscaleID.ts.net:8080"
network_ok, network_err = bridge:_preflightNetwork()
assert(network_ok, tostring(network_err))
assert(#dns_lookups == 0, "the preflight must leave name resolution to the request")

local reachable_url = bridge.server_url
bridge.server_url = ""
assert(not bridge:_preflightNetwork(), "a missing server URL must still stop the request")
bridge.server_url = reachable_url

local handle = assert(io.open(bridge.log_path, "r"),
    "BridgeSync startup did not create bridge_sync.log")
local log_contents = handle:read("*a")
handle:close()
assert(log_contents:find("SQLite state manager initialized", 1, true),
    "BridgeSync startup did not persist its first SQLite log message")

bridge.pending_annotation_closes = {}
bridge:_enqueuePendingAnnotationClose("/books/one.epub", {
    hash = string.rep("1", 32),
    annotations = { { datetime = "now" } },
})
bridge:_enqueuePendingAnnotationClose("/books/one.epub", {
    hash = string.rep("1", 32),
    annotations = { { datetime = "later" } },
})
assert(#bridge.pending_annotation_closes == 1,
    "close annotation snapshots must be deduplicated by book")
assert(sqlite_values.pending_annotation_closes ~= nil,
    "close annotation snapshots must be persisted")

annotation_exchange_ok = false
assert(bridge:_uploadPendingAnnotationCloses() == false)
assert(#bridge.pending_annotation_closes == 1,
    "failed close annotation snapshots must remain queued")
annotation_exchange_ok = true
assert(bridge:_uploadPendingAnnotationCloses() == true)
assert(#bridge.pending_annotation_closes == 0,
    "successful close annotation snapshots must leave the queue")

bridge.close_book_sync_scheduled = true
bridge:_scheduleTask("book_sync", 5, function() end)
bridge:_cancelAutomaticTasks()
assert(#init_unscheduled > 0 and bridge.scheduled_tasks.book_sync == nil,
    "suspend cancellation must unschedule named automatic work")
assert(bridge.needs_wake_sync == true,
    "cancelled book sync must remain eligible after resume")

local oversized_log = assert(io.open(bridge.log_path, "wb"))
oversized_log:write(string.rep("x", 512 * 1024))
oversized_log:close()
bridge:_appendLog("info", "rotated")
local rotated = io.open(bridge.log_path .. ".1", "rb")
assert(rotated, "oversized device logs must rotate to a bounded backup")
rotated:close()
local active_log = assert(io.open(bridge.log_path, "rb"))
assert((active_log:seek("end") or 0) < 1024,
    "active device log must restart small after rotation")
active_log:close()

bridge:logWarn("Book sync completed with one deferred download")
assert(bridge:_uploadDeviceLogTail("book_sync", "partial") == true)
assert(#uploaded_log_payloads == 1)
assert(uploaded_log_payloads[1].operation == "book_sync")
assert(uploaded_log_payloads[1].status == "partial")

bridge.pending_sessions = {
    { session_id = "session-1", abs_id = "book-1" },
}
bridge.sqlite_state.mark_sessions_uploaded = function()
    return false
end
local upload_ok = bridge:_uploadSessions()
assert(upload_ok == false,
    "session upload must fail locally when SQLite acknowledgement cannot be persisted")
assert(#bridge.pending_sessions == 1,
    "unacknowledged sessions must remain queued for retry")

bridge.sqlite_state.mark_sessions_uploaded = function()
    return true
end
upload_ok = bridge:_uploadSessions()
assert(upload_ok == true,
    "session upload must complete once SQLite acknowledgement succeeds")
assert(#bridge.pending_sessions == 0,
    "acknowledged sessions must be removed from the in-memory queue")
assert(#uploaded_log_payloads == 3,
    "each attempted session upload must report its device log tail")
assert(uploaded_log_payloads[2].operation == "session_upload")
assert(uploaded_log_payloads[2].status == "failure")
assert(uploaded_log_payloads[3].status == "success")
local plugin_meta = assert(loadfile(plugin_dir .. "/_meta.lua"))()
assert(uploaded_log_payloads[3].plugin_version == plugin_meta.version,
    "telemetry must report the installed _meta.lua version")
assert(type(sqlite_values.device_log_upload_offset) == "number",
    "successful telemetry must persist the acknowledged log byte offset")

local saw_ack_failure = false
for _, line in ipairs(uploaded_log_payloads[2].lines or {}) do
    if line:find("local SQLite acknowledgement failed", 1, true) then
        saw_ack_failure = true
        break
    end
end
assert(saw_ack_failure,
    "failure telemetry must include the local SQLite acknowledgement diagnostic")

bridge._loadStateItems = function()
    return {
        ["kobo-book"] = {
            local_path = "/mnt/onboard/Koreaderbooks/Title.epub",
            filename = "Title.epub",
            content_hash = "hash-1",
        },
    }
end
assert(bridge:_resolveAbsId("/mnt/onboard/KoreaderBooks/Title.epub") == "kobo-book",
    "managed Kobo paths must resolve across case-only directory differences")
bridge.ui.document = { file = "/mnt/onboard/KoreaderBooks/Title.epub" }
assert(bridge:_isCurrentDocument("/mnt/onboard/Koreaderbooks/Title.epub"),
    "the open-book guard must compare managed Kobo paths case-insensitively")

local saved_items = nil
bridge.delete_removed_books = true
bridge._ensureDirectory = function() return true end
bridge._getStateScalar = function() return "old-revision" end
local keep_path = bridge.download_dir .. "/Keep.epub"
local manifest_extra = {}
local deleted_paths = {}
bridge._loadStateItems = function()
    return {
        ["kobo-book"] = {
            local_path = "/mnt/onboard/Koreaderbooks/Title.epub",
            filename = "Title.epub",
            content_hash = "hash-1",
        },
        ["keep-book"] = { local_path = keep_path, filename = "Keep.epub", content_hash = "hash-keep" },
    }
end
bridge._fileExists = function() return true end
bridge.api.getManifest = function()
    local manifest = {
        revision = "new-revision",
        books = { { abs_id = "keep-book", filename = "Keep.epub", content_hash = "hash-keep" } },
    }
    for key, value in pairs(manifest_extra) do manifest[key] = value end
    return true, manifest
end
bridge._saveState = function(_, items)
    saved_items = items
    return true
end
bridge._isCurrentDocument = function() return false end
bridge._deleteManagedFile = function(_, path)
    deleted_paths[#deleted_paths + 1] = path
    return false, "permission denied"
end
local delete_result = bridge:_runSync()
assert(delete_result.deleted == 0 and delete_result.errors == 1,
    "failed managed-file removal must be reported as an error, not a deletion")
assert(saved_items["kobo-book"] ~= nil,
    "failed managed-file removal must retain state for a later retry")

-- A book the server could not resolve this cycle is not a removal.
deleted_paths = {}
manifest_extra = { unavailable_abs_ids = { "kobo-book" } }
local unavailable_result = bridge:_runSync()
assert(#deleted_paths == 0 and unavailable_result.errors == 0,
    "an entry listed in unavailable_abs_ids must never be deleted")
assert(saved_items["kobo-book"] ~= nil, "an unavailable entry must stay in state")

-- An empty manifest against local managed books is a server outage, not a mass removal.
deleted_paths = {}
manifest_extra = { books = {} }
local empty_result = bridge:_runSync()
assert(#deleted_paths == 0 and empty_result.deleted == 0 and empty_result.errors == 0,
    "an empty manifest must skip the delete pass")
assert(saved_items["kobo-book"] ~= nil and saved_items["keep-book"] ~= nil,
    "an empty manifest must leave every managed entry in state")

-- Collections: an older bridge (404) falls back to the manifest's shelves; a
-- manifest whose revision is unchanged still plans collections, with the same fallback.
manifest_extra = { books = { { abs_id = "keep-book", filename = "Keep.epub", content_hash = "hash-keep",
    shelves = { "Owned" } } } }
bridge.api.getDeviceCollections = function() return false, "HTTP 404", 404 end
local fallback = bridge:_runSync().collections
assert(fallback and fallback.status == "ok"
    and fallback.by_path[keep_path] and fallback.by_path[keep_path][1] == "Owned",
    "an older bridge must fall back to the manifest's shelves")
local planned = 0
bridge.api.getDeviceCollections = function() planned = planned + 1; return false, "HTTP 503", 503 end
bridge._getStateScalar = function() return "new-revision" end
local unchanged_result = bridge:_runSync()
bridge.api.getDeviceCollections = function() return false, "HTTP 404", 404 end
manifest_extra = {}
local stored_items = bridge._loadStateItems
bridge._loadStateItems = function()
    return { ["keep-book"] = { local_path = keep_path, shelves = { "Owned" } } }
end
local unchanged_fallback = bridge:_runSync()
bridge._loadStateItems = stored_items
bridge._getStateScalar = function() return "old-revision" end
assert(unchanged_result.unchanged and planned == 1 and unchanged_result.collections.status == "error",
    "an unchanged manifest must still plan collections")
assert(unchanged_fallback.unchanged and unchanged_fallback.collections.status == "ok"
    and unchanged_fallback.collections.by_path[keep_path]
    and unchanged_fallback.collections.by_path[keep_path][1] == "Owned",
    "an older bridge with an unchanged manifest must fall back to the stored shelves")
bridge.api.getDeviceCollections = nil
manifest_extra = {}

local marked_session_ids = nil
bridge.pending_sessions = {
    { session_id = "session-accepted", abs_id = "book-1" },
    { session_id = "session-rejected", abs_id = "missing-book" },
}
bridge.api.uploadSessions = function()
    return true, 200, "__partial_session_response__"
end
bridge.sqlite_state.mark_sessions_uploaded = function(_, session_ids)
    marked_session_ids = session_ids
    return true
end
upload_ok = bridge:_uploadSessions()
assert(upload_ok == false,
    "a partial server acknowledgement must keep the upload job retryable")
assert(#marked_session_ids == 1 and marked_session_ids[1] == "session-accepted",
    "only server-accepted sessions may be acknowledged in local SQLite")
assert(#bridge.pending_sessions == 1
        and bridge.pending_sessions[1].session_id == "session-rejected",
    "server-rejected sessions must remain queued for recovery")

-- A forked child must never fork again. BridgeSync wires bridge_api_client's
-- request_runner to _runInSubprocess, so every non-download HTTP request issued
-- from inside an already-forked child re-entered this function. The child
-- inherits the running coroutine, so it forked a grandchild and then yielded
-- itself back into a copy of the parent's UIManager loop, leaving a second
-- instance of the app on the same screen and input devices: an outright crash
-- on Kindle (#401), and on Android a child that died before writing a result,
-- which surfaced as a bare "Authentication failed" (#370).
local FFIUtilStub = require("ffi/util")
local fork_calls = 0
local child_output = nil

local function stub_fork(run_child)
    FFIUtilStub.runInSubProcess = function(child_func)
        fork_calls = fork_calls + 1
        child_output = nil
        -- The child body runs in-process, which is what makes a nested fork
        -- observable: the coroutine is still running, exactly as it is inside
        -- a real forked child.
        if run_child then child_func(4242, 7) end
        return 4242, 8
    end
end
FFIUtilStub.writeToFD = function(_, payload) child_output = payload end
FFIUtilStub.isSubProcessDone = function() return true end
FFIUtilStub.getNonBlockingReadSize = function()
    return (child_output and #child_output > 0) and 1 or 0
end
FFIUtilStub.readAllFromFD = function() return child_output end

-- Stands in for UIManager: _runInSubprocess yields between polls and expects
-- something outside the coroutine to resume it.
local function drive(fn)
    local co = coroutine.create(fn)
    local results = table.pack(coroutine.resume(co))
    while coroutine.status(co) == "suspended" do
        results = table.pack(coroutine.resume(co, true))
    end
    assert(results[1], "subprocess driver errored: " .. tostring(results[2]))
    return table.unpack(results, 2, results.n)
end

stub_fork(true)
bridge._in_subprocess = nil
local nested_ok, nested_value = drive(function()
    return bridge:_runInSubprocess(function()
        -- What bridge_api_client does for every non-download request.
        local inner_ok, inner_result = bridge:_runInSubprocess(function()
            return "http-result"
        end)
        return inner_ok and inner_result or nil
    end)
end)
assert(fork_calls == 1,
    "a forked child must run nested subprocess work inline instead of forking again")
assert(nested_ok and nested_value == "http-result",
    "the nested inline result must still reach the caller")

-- A child that dies without writing must not read as success. Returning a bare
-- true handed callers an empty result set, which testConnection renders as its
-- generic "Authentication failed" and the update check as "Version check
-- failed" - a crashed subprocess disguised as a rejected login (#370).
stub_fork(false)
bridge._in_subprocess = nil
local dead_ok, dead_reason = drive(function()
    return bridge:_runInSubprocess(function() return "unreachable" end)
end)
assert(dead_ok == false and dead_reason == "subprocess produced no result",
    "a subprocess that exits without a result must be reported as a failure")
bridge._in_subprocess = nil

-- Suspend kills the running child on purpose. That was logged as
-- "Reading stats sync subprocess failed subprocess produced no result" (fleet 9909).
do
    local real_terminate = FFIUtilStub.terminateSubProcess
    FFIUtilStub.terminateSubProcess = function() return true end
    local real_log_err, real_coordinator = bridge.logErr, bridge.sync_coordinator
    bridge.sync_coordinator = nil
    local errors = {}
    local function interrupted(call, partial_output)
        local co = coroutine.create(call)
        assert(coroutine.resume(co))
        assert(coroutine.status(co) == "suspended", "the call must be waiting on its child")
        child_output = partial_output
        bridge:_abandonRunningWork("suspend")
        local resumed, result, reason = coroutine.resume(co, true)
        assert(resumed and coroutine.status(co) == "dead", tostring(result))
        return result, reason
    end
    local ok, reason = interrupted(function()
        return bridge:_runInSubprocess(function() return "unreachable" end)
    end)
    assert(ok == false and reason ~= "subprocess produced no result",
        "a child stopped by suspend must be told apart from one that died")

    bridge.logErr = function(_, ...) errors[#errors + 1] = table.concat({ ... }, " ") end
    local saved = { bridge._preflightNetwork, bridge.server_url, bridge.username, bridge.key,
        bridge.sync_in_progress, bridge._snapshotStatsSyncState, bridge._managedPathsSnapshot }
    bridge._preflightNetwork = function() return true end
    bridge.server_url, bridge.username, bridge.key = "http://bridge", "reader", "key"
    bridge.sync_in_progress = false
    bridge._snapshotStatsSyncState = function() return {} end
    bridge._managedPathsSnapshot = function() return {} end
    assert(interrupted(function() return bridge:syncReadingStats(true) end) == false)
    assert(#errors == 0, "a sync stopped by suspend must not log an error: " .. tostring(errors[1]))
    assert(bridge.sync_in_progress == false, "a sync stopped by suspend must not stay marked running")

    -- The same, with the child stopped halfway through writing its result.
    local buffer = require("string.buffer")
    local real_decode = buffer.decode
    buffer.decode = function() error("truncated buffer") end
    assert(interrupted(function() return bridge:syncReadingStats(true) end, "half a res") == false)
    assert(#errors == 0, "a half-written result after suspend must not log an error: " .. tostring(errors[1]))
    -- A child that wrote garbage on its own is still a failure.
    local broken_ok, broken_reason = drive(function()
        local run = FFIUtilStub.runInSubProcess
        FFIUtilStub.runInSubProcess = function(...)
            local pid, fd = run(...)
            child_output = "garbage"
            return pid, fd
        end
        local garbage_ok, garbage_reason = bridge:_runInSubprocess(function() return "unreachable" end)
        FFIUtilStub.runInSubProcess = run
        return garbage_ok, garbage_reason
    end)
    assert(broken_ok == false and tostring(broken_reason):find("truncated buffer", 1, true),
        "a malformed result without suspend must still be reported")
    buffer.decode, child_output = real_decode, nil
    bridge._preflightNetwork, bridge.server_url, bridge.username, bridge.key,
        bridge.sync_in_progress, bridge._snapshotStatsSyncState, bridge._managedPathsSnapshot =
        table.unpack(saved, 1, 7)
    bridge.logErr, bridge.sync_coordinator = real_log_err, real_coordinator
    FFIUtilStub.terminateSubProcess = real_terminate
    bridge._in_subprocess = nil
end

-- Session rejection reasons. A session the bridge will never accept used to sit
-- in the queue re-uploading on every wake: after a match was deleted the device
-- logged "Session upload partially accepted: 0 accepted, 3 retained for retry"
-- on every single wake, and the bridge logged "Session upload: book not found"
-- to match, forever.
bridge.session_upload_attempts = {}
bridge.pending_sessions = {}

assert(bridge:_shouldAbandonSession({ session_id = "bad" }, { reason = "invalid_session" }),
    "a malformed session can never become valid and must be abandoned at once")
assert(not bridge:_shouldAbandonSession({ session_id = "t" }, { reason = "record_failed" }),
    "a transient bridge-side failure must stay queued for retry")
assert(not bridge:_shouldAbandonSession({ session_id = "t2" }, nil),
    "a rejection carrying no reason must stay queued for retry")

-- book_not_found recovers if the same file is matched again, so it gets a
-- bounded number of attempts rather than an instant drop or an endless retry.
local gone = { session_id = "gone", abs_id = "ebook-89a7f7b8d25f2391" }
local gone_attempts = 0
while not bridge:_shouldAbandonSession(gone, { reason = "book_not_found" }) do
    gone_attempts = gone_attempts + 1
    assert(gone_attempts < 20, "book_not_found never stopped retrying")
end
gone_attempts = gone_attempts + 1
assert(gone_attempts == 5,
    "book_not_found must be abandoned on the 5th attempt, got " .. tostring(gone_attempts))

-- Attempt counters for sessions that have left the queue must not accumulate.
bridge.pending_sessions = { { session_id = "still-queued" } }
bridge.session_upload_attempts["still-queued"] = 2
bridge:_pruneSessionUploadAttempts()
assert(bridge.session_upload_attempts["still-queued"] == 2,
    "pruning dropped the counter for a session that is still queued")
assert(bridge.session_upload_attempts["gone"] == nil,
    "pruning kept the counter for a session that is no longer queued")

-- A book the reader added outside Bridge Sync is identified by hash. With
-- KOReader's progress sync on filename checksums, the bridge links that
-- filename hash to the book, so a session carrying the content hash instead
-- was rejected as book_not_found and its reading time lost.
do
    local LuaSettings = require("luasettings")
    local original_open = LuaSettings.open
    local kosync_settings
    LuaSettings.open = function(self, path)
        if path == settings_dir .. "/kosync.lua" then
            return { readSetting = function(_, key)
                if key == "settings" then return kosync_settings end
            end }
        end
        return original_open(self, path)
    end

    local managed = {}
    local reader = BridgeSync:new{
        is_enabled = true,
        session_tracking_enabled = true,
        ui = { document = { file = "/storage/emulated/0/Documents/David Scott Hay - The Butcher of Nazareth.epub", info = {} } },
        _resolveAbsId = function(_, path) return managed[path] end,
        _calculateBookHash = function() return "content-hash" end,
        logInfo = function() end,
    }
    local function session_hash()
        reader:startSession()
        return reader.current_session.document_hash
    end

    kosync_settings = { checksum_method = 1 }
    assert(session_hash() == "David Scott Hay - The Butcher of Nazareth.epub",
        "with filename checksums a session must carry the hash of the file name")
    kosync_settings = { checksum_method = 0 }
    assert(session_hash() == "content-hash",
        "with binary checksums a session must keep the content hash")
    kosync_settings = nil
    assert(session_hash() == "content-hash",
        "without KOReader sync settings a session must keep the content hash")

    -- KOReader kept these settings in the reader settings until its 20260623 migration.
    G_reader_settings = { readSetting = function(_, key)
        if key == "kosync" then return { checksum_method = 1 } end
    end }
    assert(session_hash() == "David Scott Hay - The Butcher of Nazareth.epub",
        "an older KOReader's filename checksum setting must be honored too")
    G_reader_settings = nil

    kosync_settings = { checksum_method = 1 }
    managed[reader.ui.document.file] = "abs-1"
    assert(session_hash() == nil and reader.current_session.abs_id == "abs-1",
        "a managed download is identified by its abs_id, not a hash")

    LuaSettings.open = original_open
end

-- Drive the real manifest sweep: failed publication must keep the old file,
-- its progress sidecar and its tracked entry, and leave the revision retryable.
local function file_bytes(path)
    local handle = io.open(path, "rb")
    if not handle then return nil end
    local bytes = handle:read("*a")
    handle:close()
    return bytes
end
local function write_bytes(path, bytes)
    local handle = assert(io.open(path, "wb"))
    handle:write(bytes)
    handle:close()
end
for _, failure in ipairs({ "missing", "empty", "size", "hash", "rename", "rename_eexist", "success" }) do
    local target = settings_dir .. "/replacement.epub"
    local temp_path = target .. ".part"
    local backup_path = target .. ".bak"
    write_bytes(target, "old-good-book")
    local previous = { local_path = target, filename = "replacement.epub", content_hash = "old-good-book" }
    local items = { replacement = previous }
    local sidecar_removed = false
    local saved_revision
    local sync = BridgeSync:new{
        download_dir = settings_dir,
        _ensureDirectory = function() return true end,
        _getStateScalar = function() return "old-revision" end,
        _loadStateItems = function() return items end,
        _buildHashIndex = function() return {} end,
        _fileExists = function(_, path) return file_bytes(path) ~= nil end,
        _calculateBookHash = function(_, path) return file_bytes(path) end,
        _safeRemove = function(_, path) os.remove(path) end,
        _removeTree = function() error("must use KOReader metadata API, not .epub.sdr") end,
        _saveState = function(_, saved, revision) items = saved; saved_revision = revision end,
        logInfo = function() end,
        logWarn = function() end,
        api = {
            getManifest = function() return true, { revision = "new-revision", books = {
                { abs_id = "replacement", filename = "replacement.epub", content_hash = "new-book",
                  size = 8, download_path = "/book" },
            } } end,
            downloadBook = function(_, _, path)
                if failure ~= "missing" then
                    write_bytes(path, failure == "empty" and "" or failure == "size" and "short"
                        or failure == "hash" and "bad-book" or "new-book")
                end
                return true
            end,
        },
    }
    local real_rename = os.rename
    metadata_purge_hook = function(path)
        assert(path == target and file_bytes(target) == "new-book",
            "old metadata must only be purged after successful publication")
        sidecar_removed = true
    end
    -- The retry after a Windows EEXIST fallback moves the destination aside
    -- and republishes it, so the "previous good file" guarantee only holds
    -- for the FIRST publication attempt on a given book, not every rename
    -- call - the move-aside and restore calls are distinguished by path,
    -- not counted as publication attempts.
    local first_publish_attempt = true
    os.rename = function(src, dst)
        if src == target and dst == backup_path then
            -- The fallback's move-aside: let it actually happen so the
            -- retry (and a possible restore) have a real backup to work
            -- with.
            return real_rename(src, dst)
        end
        if src == backup_path and dst == target then
            -- The fallback's restore after a failed retry.
            return real_rename(src, dst)
        end
        local is_first_call = first_publish_attempt
        first_publish_attempt = false
        if is_first_call then
            assert(file_bytes(dst) == "old-good-book", "publication deleted the previous good file")
        end
        if failure == "rename" then return nil, "No such file or directory" end
        if failure == "rename_eexist" and is_first_call then
            -- os.rename is C rename(): on Windows it fails with EEXIST when
            -- the destination already exists, instead of POSIX's atomic
            -- replace-on-rename.
            return nil, "EEXIST: file already exists"
        end
        -- Model KOReader's POSIX replace on Windows too (or the retry once
        -- the fallback has moved the destination aside).
        os.remove(dst)
        return real_rename(src, dst)
    end
    local ok, result = pcall(function() return sync:_runSync() end)
    os.rename = real_rename
    metadata_purge_hook = nil
    assert(ok, result)
    if failure == "success" or failure == "rename_eexist" then
        assert(result.downloaded == 1 and result.errors == 0)
        assert(file_bytes(target) == "new-book" and items.replacement.content_hash == "new-book")
        assert(sidecar_removed and saved_revision == "new-revision")
    else
        assert(result.errors == 1 and result.downloaded == 0, failure .. " must fail closed")
        assert(file_bytes(target) == "old-good-book", failure .. " lost the previous book")
        assert(items.replacement == previous and not sidecar_removed, failure .. " lost progress state")
        assert(saved_revision == "", failure .. " must remain retryable")
    end
    assert(file_bytes(target .. ".part") == nil, "partial file leaked")
    assert(file_bytes(backup_path) == nil, "backup file leaked")
    os.remove(target)
end

-- Resolve source metadata before removing its bytes (including hash storage),
-- and let KOReader handle real .sdr and centralized metadata locations.
do
    metadata_events = {}
    local original = settings_dir .. "/goddess.epub"
    local renamed = settings_dir .. "/renamed.epub"
    write_bytes(original, "goddess")
    local sync = BridgeSync:new{
        _safeRemove = function(_, path) os.remove(path); return true end,
        _removeTree = function() error("wrong .epub.sdr path") end,
    }
    assert(sync:_moveFile(original, renamed))
    assert(metadata_events[1] and metadata_events[1][1] == "open"
        and metadata_events[1][2] == original, "rename must resolve original metadata")
    assert(metadata_events[2] and metadata_events[2][1] == "move"
        and metadata_events[2][2] == original and metadata_events[2][3] == renamed)
    metadata_events = {}
    assert(sync:_deleteManagedFile(renamed))
    assert(metadata_events[1][1] == "open" and metadata_events[2][1] == "purge")
    assert(file_bytes(renamed) == nil)
    metadata_events = {}
    sync._safeRemove = function() return false, "permission denied" end
    local ok = sync:_deleteManagedFile(original)
    assert(not ok and #metadata_events == 1, "failed deletion must retain metadata")
end

-- A failed move must never cost the book already at the destination.
do
    metadata_events = {}
    local source = settings_dir .. "/move-source.epub"
    local target = settings_dir .. "/move-target.epub"
    local real_rename = os.rename
    for _, mode in ipairs({ "always_fails", "eexist_then_ok" }) do
        write_bytes(source, "new")
        write_bytes(target, "old")
        local sync = BridgeSync:new{
            _fileExists = function(_, path) return file_bytes(path) ~= nil end,
            _safeRemove = function(_, path) os.remove(path); return true end,
        }
        os.rename = function(src, dst)
            if src == source and (mode == "always_fails" or file_bytes(dst) ~= nil) then
                return nil, "EEXIST: file already exists"
            end
            return real_rename(src, dst)
        end
        local ok_call, moved = pcall(function() return sync:_moveFile(source, target) end)
        os.rename = real_rename
        assert(ok_call, moved)
        if mode == "always_fails" then
            assert(not moved and file_bytes(target) == "old", "a failed move deleted the existing book")
        else
            assert(moved and file_bytes(target) == "new", "the move-aside retry must publish the new file")
        end
        assert(file_bytes(target .. ".bak") == nil, "backup file leaked")
        os.remove(source)
        os.remove(target)
    end
end

-- Server shelves must never replace a collection the reader made themselves,
-- while collections BridgeSync made earlier are still rebuilt.
do
    local calls = {}
    local saved_managed
    package.loaded["readcollection"] = {
        coll = { Favorites = { mine = true }, Kobo = { old = true } },
        removeCollection = function(_, name) calls[#calls + 1] = "remove:" .. name end,
        addCollection = function(_, name) calls[#calls + 1] = "add:" .. name end,
        addItem = function(_, _, name) calls[#calls + 1] = "item:" .. name end,
        write = function() end,
    }
    local sync = BridgeSync:new{
        settings = {
            readSetting = function(_, key) if key == "managed_collections" then return { "Kobo" } end end,
            saveSetting = function(_, key, value) if key == "managed_collections" then saved_managed = value end end,
            flush = function() end,
        },
        _fileExists = function() return true end,
        _refreshCollectionsUI = function() end,
        logInfo = function() end,
        logWarn = function() end,
    }
    sync:_writeCollections(sync:_shelvesFromItems({ a = { local_path = "/books/a.epub", shelves = { "Favorites", "Kobo" } } }))
    package.loaded["readcollection"] = nil
    local joined = table.concat(calls, ",")
    assert(not joined:find("Favorites", 1, true), "a reader's own collection was touched: " .. joined)
    assert(joined:find("add:Kobo", 1, true) and joined:find("item:Kobo", 1, true), "a managed shelf must be rebuilt")
    assert(#saved_managed == 1 and saved_managed[1] == "Kobo", "only BridgeSync's own collections are recorded")
end

-- Collections by hash: planned in the forked child, reconciled in the parent on
-- every sync; an error keeps what the device has, and a 404 (older bridge) is
-- reported so _runSync falls back to manifest shelves.
do
    local stored, writes, warned, logged = {}, {}, {}, {}
    local response = { true, { source = "hardcover", by_abs_id = {}, by_hash = { ABC = { "Next" } }, by_uuid = {} } }
    local write_result = "updated"
    local snapshot = {}
    local index_calls = {}
    local sync
    sync = BridgeSync:new{
        server_url = "http://bridge", username = "reader", key = "test",
        api = {
            getDeviceCollections = function() return table.unpack(response) end,
            uploadHashPairs = function() return true, { linked = 0, unresolved = 0 } end,
        },
        settings = {
            readSetting = function(_, key) return stored[key] end,
            saveSetting = function(_, key, value)
                -- The forked child's settings never reach the parent (Bridge Sync 0.9.29).
                assert(not sync._in_subprocess, "collection settings saved in the forked child")
                stored[key] = value
            end,
            delSetting = function(_, key) stored[key] = nil end,
            flush = function() end,
        },
        _buildLibraryHashIndex = function(_, _, _, read_only)
            index_calls[#index_calls + 1] = read_only
            return { abc = "/books/a.epub" }, { abc = { "/books/a.epub" } }
        end,
        _loadStateItems = function() error("collections must use the one-query managed-path snapshot") end,
        _managedPathsSnapshot = function()
            -- The child has no SQLite handle; it must use the parent's snapshot.
            assert(not sync._in_subprocess, "managed books read in the forked child")
            return snapshot
        end,
        _writeCollections = function(_, map)
            assert(not sync._in_subprocess, "collections written in the forked child")
            writes[#writes + 1] = map
            if write_result == "updated" then return "updated", 1, 1, 0 end
            return write_result
        end,
        _preflightNetwork = function() return true end,
        _snapshotStatsSyncState = function() return {} end,
        _runInSubprocess = function(self, task)
            self._in_subprocess = true
            local results = table.pack(task())
            self._in_subprocess = nil
            return true, table.unpack(results, 1, results.n)
        end,
        _currentDeviceIdentity = function() return "reader", "device-1" end,
        _collectStatisticsPayload = function() return { page_stats = {}, books = {}, device_key = "reader" } end,
        _mergeForeignStatistics = function() return {} end,
        _historyHashPairs = function() return {}, {} end,
        _runBookStatusSync = function() return {} end,
        _saveStateScalar = function() end,
        _recordSyncFingerprint = function() end,
        _showMessage = function() end,
        logInfo = function(_, ...) logged[#logged + 1] = table.concat({ ... }, " ") end,
        logWarn = function(_, ...) warned[#warned + 1] = table.concat({ ... }, " ") end,
        logErr = function(_, ...) error(table.concat({ ... }, " ")) end,
    }
    assert(sync:syncReadingStats(true), "stats sync must succeed")
    assert(#writes == 1 and writes[1]["/books/a.epub"][1] == "Next", "the matched book lands in its collection")
    assert(index_calls[1] == true, "planning indexes the library read-only")
    assert(table.concat(logged, "|"):find("Collections synced: 1 book(s), 1 collection(s), 0 removed", 1, true),
        "an update is logged with what was written")
    write_result = "unchanged"
    assert(sync:syncReadingStats(true) and #writes == 2, "every sync reconciles with KOReader's collections")
    assert(table.concat(logged, "|"):find("Collections unchanged", 1, true), "an unchanged result is logged")
    write_result = "updated"

    -- The status exchange's library index is reused, not rebuilt.
    sync._runBookStatusSync = function() return { hash_paths = { abc = { "/books/b.epub" } } } end
    index_calls = {}
    assert(sync:syncReadingStats(true) and #index_calls == 0 and writes[3]["/books/b.epub"],
        "the status exchange's index is reused")
    sync._runBookStatusSync = function() return {} end

    -- A book the bridge knows by abs_id only is placed from the parent's snapshot.
    local lfs = package.loaded["libs/libkoreader-lfs"]
    local real_attributes = lfs.attributes
    lfs.attributes = function(path, attribute)
        if path == "/books/managed.epub" and attribute == "mode" then return "file" end
        return real_attributes(path, attribute)
    end
    snapshot = { ["abs-1"] = { local_path = "/books/managed.epub" } }
    response = { true, { source = "hardcover", by_abs_id = { ["abs-1"] = { "Owned" } }, by_hash = {}, by_uuid = {} } }
    local ok_abs = sync:syncReadingStats(true)
    lfs.attributes = real_attributes
    assert(ok_abs and writes[4]["/books/managed.epub"] and writes[4]["/books/managed.epub"][1] == "Owned",
        "a managed book is placed by abs_id")
    snapshot = nil
    assert(sync:syncReadingStats(true) and #writes == 4, "an unreadable managed-book list writes nothing")
    snapshot = {}

    local n = #writes
    response = { true, { source = "hardcover", by_abs_id = {}, by_hash = {}, by_uuid = {} } }
    assert(sync:_applyCollectionPlan(sync:_collectionPlan({}, {})) == "updated" and #writes == n + 1,
        "an emptied result still clears managed collections")
    write_result = false
    assert(sync:_applyCollectionPlan(sync:_collectionPlan({}, {})) == "error" and #writes == n + 2,
        "a failed write is reported")
    write_result = "updated"
    local warned_before = #warned
    for _, bad in ipairs({
        {},
        { source = "hardcover", by_hash = {}, by_uuid = {} },
        { source = "hardcover", by_abs_id = {}, by_hash = "x", by_uuid = {} },
    }) do
        response = { true, bad }
        assert(sync:_applyCollectionPlan(sync:_collectionPlan({}, {})) == "error" and #writes == n + 2,
            "a malformed response must not clear collections")
    end
    response = { false, "HTTP 500", 500 }
    assert(sync:_applyCollectionPlan(sync:_collectionPlan({}, {})) == "error" and #writes == n + 2
        and #warned == warned_before + 4, "an error keeps current collections")
    response = { false, "HTTP 404", 404 }
    assert(sync:_collectionPlan({}, {}).status == "missing", "404 reports an older bridge")
    assert(sync:_applyCollectionPlan({ status = "ok", by_path = {} }) == "updated" and #writes == n + 3,
        "manifest shelves are written")

    -- The child's Calibre parse goes back to the parent, whose memory the next fork inherits.
    response = { true, { source = "calibre", by_abs_id = {}, by_hash = {}, by_uuid = { U = { "X" } } } }
    local calibre_plan = sync:_collectionPlan({}, {})
    assert(calibre_plan.status == "ok" and type(calibre_plan.calibre_cache) == "table",
        "a uuid plan carries the Calibre parse")
    local BC = package.loaded["bridge_collections"]
    local real_restore, restored = BC.restoreCache, nil
    BC.restoreCache = function(cache) restored = cache end
    local handed = {}
    sync:_applyCollectionPlan({ status = "error", calibre_cache = handed })
    BC.restoreCache = real_restore
    assert(restored == handed, "the parent adopts the child's Calibre parse")

    -- A failed stats upload still syncs collections, and saves no watermark,
    -- merges nothing and records no fingerprint, so the next sync uploads again.
    local saved_scalars, errs, merged, fingerprinted = 0, {}, 0, 0
    sync._saveStateScalar = function() saved_scalars = saved_scalars + 1 end
    sync._mergeForeignStatistics = function() merged = merged + 1; return {} end
    sync._recordSyncFingerprint = function() fingerprinted = fingerprinted + 1 end
    sync._collectStatisticsPayload = function()
        return { page_stats = { { md5 = "m" } }, books = {}, device_key = "reader", watermark = 9,
            db_fingerprint = "db-1" }
    end
    local batches = package.loaded["bridge_stats_batches"]
    local original_build = batches.build
    batches.build = function(rows) return { { page_stats = rows, books = {} } } end
    sync.api.uploadStatistics = function() return false, 500, "HTTP 500" end
    sync.logErr = function(_, ...) errs[#errs + 1] = table.concat({ ... }, " ") end
    response = { true, { source = "hardcover", by_abs_id = {}, by_hash = { ABC = { "After" } }, by_uuid = {} } }
    local upload_ok = sync:syncReadingStats(true)
    assert(upload_ok == false, "a failed upload fails the stats sync")
    assert(#writes == n + 4 and writes[n + 4]["/books/a.epub"][1] == "After",
        "collections still sync when the stats upload fails")
    assert(saved_scalars == 0 and merged == 0 and fingerprinted == 0 and errs[1]
        and errs[1]:find("HTTP 500", 1, true), "nothing is recorded and the failure is reported")
    sync.api.uploadStatistics = function() return true, 200, "" end
    assert(sync:syncReadingStats(true) and merged == 1 and fingerprinted == 1 and saved_scalars > 0,
        "a successful upload merges and records")
    batches.build = original_build
end

-- Writing collections: Bridge Sync's own carry their name as a mark, names an
-- older version recorded are trusted once, every sync repairs what changed on
-- the device, only what differs is rebuilt, and a write that failed or never
-- reached collection.lua reloads KOReader's collections from the file.
do
    local function copy(value)
        if type(value) ~= "table" then return value end
        local out = {}
        for k, v in pairs(value) do out[k] = copy(v) end
        return out
    end
    local function count(t)
        local c = 0
        for _ in pairs(t or {}) do c = c + 1 end
        return c
    end
    local function fakeCollections(initial)
        local RC = { coll = {}, coll_settings = {}, writes = 0, reads = 0, scans = 0, rebuilt = {}, last_read_time = 5 }
        for name, files in pairs(initial) do
            RC.coll[name] = {}
            for _, file in ipairs(files) do RC.coll[name][file] = { file = file, order = 1 } end
            RC.coll_settings[name] = { order = 1 }
        end
        local function save(self) self.disk = { coll = copy(self.coll), coll_settings = copy(self.coll_settings) } end
        save(RC)
        -- Like KOReader, reload only when the file is newer than the last read.
        function RC:_read()
            self.reads = self.reads + 1
            if self.last_read_time == 0 then
                self.coll, self.coll_settings = copy(self.disk.coll), copy(self.disk.coll_settings)
                self.last_read_time = 5
            end
        end
        function RC:write()
            self.writes = self.writes + 1
            -- LuaSettings:flush() ignores a failed write.
            if not self.lose_writes then save(self) end
        end
        -- The reader changes collections on the device.
        function RC:edit(change) change(self.coll, self.coll_settings); save(self) end
        function RC:isFileInCollection(file, name) return self.coll[name] ~= nil and self.coll[name][file] ~= nil end
        function RC:addCollection(name)
            self.rebuilt[#self.rebuilt + 1] = name
            self.coll_settings[name] = { order = 9 }
            self.coll[name] = {}
        end
        function RC:removeCollection(name) self.coll[name] = nil; self.coll_settings[name] = nil end
        function RC:addItem(file, name)
            if self.fail_on == file then error("addItem failed") end
            local order
            if not self.coll_settings[name].collate then
                self.scans = self.scans + 1
                order = 1
            end
            self.coll[name][file] = { file = file, order = order }
        end
        return RC
    end
    local stored = { managed_collections = { "Kobo" } }
    local logged = {}
    local RC = fakeCollections({ Kobo = { "/b/old.epub" }, Mine = { "/b/a.epub" } })
    package.loaded["readcollection"] = RC
    local sync = BridgeSync:new{
        settings = {
            readSetting = function(_, key) return stored[key] end,
            saveSetting = function(_, key, value) stored[key] = value end,
            flush = function() end,
        },
        _fileExists = function() return true end,
        _refreshCollectionsUI = function() end,
        logInfo = function(_, ...) logged[#logged + 1] = table.concat({ ... }, " ") end,
        logWarn = function() end,
    }
    local plan = { ["/b/c.epub"] = { "Kobo" }, ["/b/a.epub"] = { "Kobo", "Mine" } }
    local outcome, books, written, removed = sync:_writeCollections(plan)
    assert(outcome == "updated" and books == 2 and written == 1 and removed == 0 and RC.writes == 1,
        "a collection an older version recorded is rebuilt")
    assert(RC.coll_settings.Kobo.bridgesync == "Kobo" and stored.collections_marked, "and marked with its name")
    assert(RC.coll.Kobo["/b/a.epub"].order == 1 and RC.coll.Kobo["/b/c.epub"].order == 2
        and RC.scans == 0 and RC.coll_settings.Kobo.collate == nil, "items are numbered once, in path order")
    assert(not RC.coll.Kobo["/b/old.epub"], "a dropped item leaves")
    assert(not RC.coll_settings.Mine.bridgesync and stored.managed_collections[1] == "Kobo"
        and #stored.managed_collections == 1, "the reader's own collection is not taken over")
    assert(sync:_writeCollections(plan) == "unchanged" and RC.writes == 1, "an unchanged result writes nothing")
    local skips = 0
    for _, line in ipairs(logged) do
        if line:find("Skipping shelf Mine", 1, true) then skips = skips + 1 end
    end
    assert(skips == 1, "a name conflict is logged once per session")

    -- Repair: what the reader deleted on the device comes back on the next sync.
    RC:edit(function(coll, settings) coll.Kobo, settings.Kobo = nil, nil end)
    assert(sync:_writeCollections(plan) == "updated" and RC.coll.Kobo and RC.coll.Kobo["/b/c.epub"],
        "a deleted collection is repaired")
    RC:edit(function(coll) coll.Kobo["/b/c.epub"] = nil end)
    assert(sync:_writeCollections(plan) == "updated" and RC.coll.Kobo["/b/c.epub"], "a removed item is repaired")

    -- Only what differs is rebuilt.
    local plan_two = { ["/b/c.epub"] = { "Kobo" }, ["/b/a.epub"] = { "Kobo", "Mine" }, ["/b/t.epub"] = { "Two" } }
    RC.rebuilt = {}
    assert(sync:_writeCollections(plan_two) == "updated" and #RC.rebuilt == 1 and RC.rebuilt[1] == "Two",
        "an unchanged collection is not rebuilt")

    -- A collection the reader renamed is theirs; the name Bridge Sync wants is made again.
    RC:edit(function(coll, settings)
        coll.Keep, settings.Keep = coll.Two, settings.Two
        coll.Two, settings.Two = nil, nil
    end)
    assert(sync:_writeCollections(plan) == "unchanged" and RC.coll.Keep, "a renamed collection is not removed")
    assert(sync:_writeCollections(plan_two) == "updated" and RC.coll.Two and RC.coll.Keep
        and RC.coll_settings.Keep.bridgesync == "Two", "nor taken back")

    -- A 0.9.30 mark (true) on a recorded name is still Bridge Sync's and gets the name.
    RC:edit(function(_, settings) settings.Kobo.bridgesync = true end)
    assert(sync:_writeCollections(plan_two) == "updated" and RC.coll_settings.Kobo.bridgesync == "Kobo",
        "a 0.9.30 mark is upgraded")

    -- Two spellings of one file are one item, so the result settles.
    local FFI = package.loaded["ffi/util"]
    FFI.realpath = function(path) return (path:gsub("^/alias/", "/b/")) end
    local aliased = { ["/alias/z.epub"] = { "Zed" }, ["/b/z.epub"] = { "Zed" } }
    local first = sync:_writeCollections(aliased)
    local second = sync:_writeCollections(aliased)
    FFI.realpath = nil
    assert(first == "updated" and count(RC.coll.Zed) == 1 and RC.coll.Zed["/b/z.epub"], "paths are canonical")
    assert(second == "unchanged", "and an aliased plan is not rewritten every sync")

    -- The reader deletes Kobo and makes their own with the same name.
    RC:edit(function(coll, settings)
        coll.Kobo = { ["/b/x.epub"] = { file = "/b/x.epub", order = 1 } }
        settings.Kobo = { order = 2 }
    end)
    assert(sync:_writeCollections({}) and RC.coll.Kobo and RC.coll.Kobo["/b/x.epub"],
        "a reader's collection with a recorded name is never removed")
    assert(sync:_writeCollections(plan) and RC.coll.Kobo["/b/x.epub"] and not RC.coll.Kobo["/b/a.epub"],
        "nor replaced")

    -- A write that never reached collection.lua is a failure, not a success.
    RC.lose_writes = true
    assert(sync:_writeCollections({ ["/b/n.epub"] = { "New" } }) == false, "an unwritten collection.lua is reported")
    assert(RC.coll.New == nil, "and KOReader's collections match the file again")
    RC.lose_writes = nil

    RC.fail_on = "/b/n.epub"
    local reads = RC.reads
    assert(sync:_writeCollections({ ["/b/n.epub"] = { "New" } }) == false, "a failed write is reported")
    assert(RC.coll.New == nil and RC.reads == reads + 2, "and KOReader's collections are reloaded from disk")
    package.loaded["readcollection"] = nil

    -- With nothing to own, the one-time trust in recorded names ends.
    local fresh = {}
    package.loaded["readcollection"] = fakeCollections({})
    sync.settings.readSetting = function(_, key) return fresh[key] end
    sync.settings.saveSetting = function(_, key, value) fresh[key] = value end
    assert(sync:_writeCollections({}) == "unchanged" and fresh.collections_marked == true,
        "an empty device is marked migrated")
    package.loaded["readcollection"] = nil
end

-- A download cut off by power loss leaves a .part file; an old one is removed, a fresh one is not.
do
    local lfs = package.loaded["libs/libkoreader-lfs"]
    local real_attributes, real_dir = lfs.attributes, lfs.dir
    local times = { ["old.part"] = os.time() - 7200, ["fresh.part"] = os.time() }
    local removed = {}
    lfs.dir = function()
        local names, i = { ".", "..", "old.part", "fresh.part" }, 0
        return function() i = i + 1; return names[i] end
    end
    lfs.attributes = function(path, attribute)
        if path == "/dl" and attribute == "mode" then return "directory" end
        local name = path:match("[^/]+$")
        if attribute == "modification" then return times[name] end
        return nil
    end
    local sync = BridgeSync:new{
        download_dir = "/dl",
        _getStateScalarJSON = function() return {} end,
        _saveStateScalarJSON = function() end,
        _safeRemove = function(_, path) removed[#removed + 1] = path; return true end,
    }
    local ok_call, err = pcall(function() return sync:_buildHashIndex() end)
    local cache_saves = 0
    sync._saveStateScalarJSON = function() cache_saves = cache_saves + 1 end
    local ok_planning, planning_err = pcall(function() return sync:_buildHashIndex(true) end)
    lfs.attributes, lfs.dir = real_attributes, real_dir
    assert(ok_call, err)
    assert(ok_planning, planning_err)
    assert(#removed == 1 and removed[1] == "/dl/old.part", "only a stale .part is removed: " .. table.concat(removed, ","))
    assert(cache_saves == 0, "a read-only index for planning removes nothing and saves no hash cache")
end

-- The Kindle downloaded Household Inheritance then deleted it through its old
-- ebook ID. Run the actual forked book-sync entry point and repeat the sync to
-- prove both file retention and SQLite revision persistence.
do
    local filename = "Household Inheritance.epub"
    local target = settings_dir .. "/" .. filename
    local old_id, new_id = "ebook-c84f08fa7c356f9d", "bookorbit:6043"
    local items = { [old_id] = {
        local_path = target, filename = filename, content_hash = "book-bytes",
    } }
    local revision = "old-revision"
    local downloads, deletions = 0, 0
    local SQLite = require("bridge_sqlite_state")
    local original_new = SQLite.new
    SQLite.new = function()
        return {
            init = function() return true end,
            get_setting = function() return revision end,
            get_all_books = function()
                local ids = {}
                for id in pairs(items) do ids[#ids + 1] = id end
                return ids
            end,
            get_all_state_items_for_book = function(_, id) return items[id] end,
            get_managed_paths = function()
                local paths = {}
                for id, entry in pairs(items) do paths[id] = entry.local_path end
                return paths
            end,
            replace_state = function(_, saved, saved_revision)
                items, revision = saved, saved_revision
                return true
            end,
        }
    end
    preload("apps/filemanager/filemanager", empty_module)
    local sync = BridgeSync:new{
        server_url = "http://bridge", username = "reader", key = "test",
        sqlite_available = true, sqlite_state = SQLite:new(),
        state = { readSetting = function() error("book sync read stale LuaSettings") end },
        download_dir = settings_dir, delete_removed_books = true,
        _preflightNetwork = function() return true end,
        _ensureDirectory = function() return true end,
        _buildHashIndex = function() return {} end,
        _fileExists = function(_, path) return file_bytes(path) ~= nil end,
        _calculateBookHash = function(_, path) return file_bytes(path) end,
        _removeTree = function() end,
        _isCurrentDocument = function() return false end,
        _deleteManagedFile = function(_, path)
            deletions = deletions + 1
            os.remove(path)
            return true
        end,
        _maybeAutoSyncStats = function() end,
        _uploadDeviceLogTail = function() end,
        logInfo = function() end, logWarn = function() end, logErr = function() end,
        api = {
            getManifest = function() return true, { revision = "new-revision", books = {
                { abs_id = new_id, filename = filename, content_hash = "book-bytes",
                  size = 10, download_path = "/book" },
            } } end,
            downloadBook = function(_, _, path)
                downloads = downloads + 1
                write_bytes(path, "book-bytes")
                return true
            end,
        },
    }
    stub_fork(true)
    assert(drive(function() return sync:syncFromBridge(true) end),
        "forked book sync must use its own SQLite connection")
    assert(file_bytes(target) == "book-bytes" and deletions == 0,
        "Household Inheritance was downloaded then deleted through its retired ebook ID")
    assert(items[old_id] == nil and items[new_id] and revision == "new-revision",
        "book sync must persist the replacement ID and revision in SQLite")
    sync._in_subprocess = nil
    assert(drive(function() return sync:syncFromBridge(true) end))
    assert(downloads == 1 and file_bytes(target) == "book-bytes",
        "the next sync must retain Household Inheritance without downloading it again")
    SQLite.new = original_new
    os.remove(target)
end

-- A reader's own copies report their hash pairs before the status exchange, so
-- the bridge has linked them by the time merged statuses come back.
do
    local calls = {}
    local logged = {}
    local reader = BridgeSync:new{
        api = {
            uploadHashPairs = function(_, payload)
                calls[#calls + 1] = "pairs"
                assert(payload.device == "reader" and payload.device_id == "device-1",
                    "the pair upload must carry the device identity")
                assert(#payload.pairs == 1 and payload.pairs[1].content_hash == "c1",
                    "the pair upload must carry the history pairs")
                return true, { linked = 1, unresolved = 0 }
            end,
        },
        _currentDeviceIdentity = function() return "reader", "device-1" end,
        _collectStatisticsPayload = function() return { page_stats = {}, books = {}, device_key = "reader" } end,
        _mergeForeignStatistics = function() return {} end,
        _historyHashPairs = function()
            return { { content_hash = "c1", filename_hash = "f1", filename = "Own.epub" } }, { c1 = "/docs/Own.epub" }
        end,
        _runBookStatusSync = function() calls[#calls + 1] = "status"; return {} end,
        logInfo = function() end,
        logWarn = function(_, ...) logged[#logged + 1] = table.concat({ ... }, " ") end,
    }

    reader:_runStatisticsSync({})
    assert(calls[1] == "pairs" and calls[2] == "status",
        "hash pairs must upload before the status exchange, got " .. table.concat(calls, ","))

    calls, logged = {}, {}
    reader.api.uploadHashPairs = function() calls[#calls + 1] = "pairs"; return false, "HTTP 500" end
    reader:_runStatisticsSync({})
    assert(calls[2] == "status", "a failed pair upload must not stop the status exchange")
    assert(#logged > 0 and logged[1]:find("HTTP 500", 1, true), "a failed pair upload must be logged")

    -- Status sync sees the reader's own copies; a managed copy wins a shared hash.
    reader._buildHashIndex = function() return { shared = "/managed/Book.epub" } end
    reader._historyHashPairs = function()
        return {}, { shared = "/docs/Book.epub", own = "/docs/Own.epub" }
    end
    local index, paths = reader:_buildLibraryHashIndex()
    assert(index.shared == "/managed/Book.epub", "the managed copy must win a shared content hash")
    assert(index.own == "/docs/Own.epub", "the library index must include the reader's own copies")
    assert(#paths.shared == 2, "collections see every copy of the same bytes")

    reader._buildHashIndex = function() return { shared = "/managed/Book.epub" }, { shared = { "/managed/Book.epub" } } end
    reader._historyHashPairs = function()
        return {}, { shared = "/docs/Book.epub" }, { shared = { "/docs/Book.epub", "/sd/Book.epub" } }
    end
    local _, all_paths = reader:_buildLibraryHashIndex()
    assert(#all_paths.shared == 3, "every history copy of a hash is kept")
end

-- One stats sync reads the history sidecars once, for both the pair upload and
-- the status exchange.
do
    local BookStatus = require("bridge_book_status")
    local original_collect = BookStatus.collect
    local original_apply = BookStatus.apply
    local history_reads = 0
    local status_index
    BookStatus.collect = function(hash_index) status_index = hash_index; return {} end
    BookStatus.apply = function() return { applied = 0, unchanged = 0, deferred = 0, errors = 0 } end
    local reader = BridgeSync:new{
        api = {
            uploadHashPairs = function() return true, { linked = 0, unresolved = 0 } end,
            uploadBookStatus = function() return true, { accepted = 0 } end,
            getMergedBookStatus = function() return true, { books = {} } end,
        },
        _currentDeviceIdentity = function() return "reader", "device-1" end,
        _collectStatisticsPayload = function() return { page_stats = {}, books = {}, device_key = "reader" } end,
        _mergeForeignStatistics = function() return {} end,
        _buildHashIndex = function() return {} end,
        _currentDocumentPath = function() return nil end,
        _historyHashPairs = function()
            history_reads = history_reads + 1
            return { { content_hash = "c1", filename_hash = "f1", filename = "Own.epub" } }, { c1 = "/docs/Own.epub" }
        end,
        logInfo = function() end,
        logWarn = function() end,
    }

    reader:_runStatisticsSync({})
    assert(history_reads == 1, "a stats sync must read the history sidecars once, read " .. history_reads)
    assert(status_index and status_index.c1 == "/docs/Own.epub",
        "the status exchange must still see the reader's own copies")

    status_index = nil
    reader._historyHashPairs = function() error("history unreadable") end
    local result = reader:_runStatisticsSync({})
    BookStatus.collect = original_collect
    BookStatus.apply = original_apply
    assert(status_index and not result.status_error,
        "an unreadable history must not stop the status exchange")
end

do
    -- KOReader's KOSync (plugins/kosync.koplugin/main.lua, v2026.07.1), reduced to what the mark
    -- rests on: updateProgress reruns itself once online (willRerunWhenOnline), reads getMetadata
    -- (nil unless "Send document metadata" is on), sends it with KOSyncClient.update_progress and,
    -- when that fails, queues an item holding that same table; closing the book offline queues
    -- getMetadata; drainQueue resends each queued item's metadata with the client.
    local sent, queue, reruns, failing, offline = {}, {}, {}, false, false
    local NetworkMgr = require("ui/network/manager")   -- the stub preloaded above: KOSync holds that same table
    function NetworkMgr:willRerunWhenOnline(callback)   -- true while offline: the callback runs once online
        if not offline then return false end
        reruns[#reruns + 1] = callback
        return true
    end
    local Client = {}
    function Client:new() return setmetatable({}, { __index = self }) end
    function Client:update_progress(_user, _key, _document, metadata, _progress, _percentage, _device, _id, callback)
        if failing then return callback(false, 500) end
        sent[#sent + 1] = { metadata = metadata }
        callback(true, 200)
    end
    package.preload["KOSyncClient"] = function() return Client end
    local raw_update, raw_rerun = Client.update_progress, NetworkMgr.willRerunWhenOnline
    local KOSync = {}
    KOSync.__index = KOSync
    function KOSync:getMetadata()
        if not self.settings.send_metadata then return end
        return { filename = "a.epub", title = "A" }
    end
    function KOSync:updateProgress(ensure_networking, interactive, on_suspend)
        if ensure_networking and NetworkMgr:willRerunWhenOnline(function()
            self:updateProgress(ensure_networking, interactive, on_suspend)
        end) then
            return
        end
        local metadata = self:getMetadata()
        local queue_item = { metadata = metadata, progress = "/body/p[1].0", percentage = 0.5 }
        local client = require("KOSyncClient"):new()
        pcall(client.update_progress, client, "reader", "key", "digest", metadata, queue_item.progress,
            queue_item.percentage, "Kobo", "device-1", function(ok)
                if not ok then queue[#queue + 1] = queue_item end
            end)
        return "pushed"   -- KOReader's answers nothing; a patch over it may
    end
    function KOSync:_onCloseDocument()
        queue[#queue + 1] = { metadata = self:getMetadata() }
    end
    function KOSync:onKOSyncToggleAutoSync(_toggle, from_menu)
        if self.toggle_fails then error("toggle failed") end
        self.settings.auto_sync = not self.settings.auto_sync
        if not self.settings.auto_sync and from_menu then
            self:updateProgress(true, true)   -- "push the current progress now so as not to lose it"
        end
        return true
    end
    function KOSync:drainQueue()
        local client = require("KOSyncClient"):new()
        for _, item in ipairs(queue) do
            client:update_progress("reader", "key", "digest", item.metadata, item.progress, item.percentage,
                "Kobo", "device-1", function() end)
        end
        queue = {}
    end
    local function new_kosync(enabled)
        local kosync = setmetatable({ settings = { send_metadata = false } }, KOSync)
        local reader = BridgeSync:new{ is_enabled = enabled, ui = { kosync = kosync } }
        reader:onReaderReady()
        return kosync, reader
    end
    local function last_mark()
        local metadata = sent[#sent].metadata
        return metadata and metadata.deliberate
    end
    local function as_sent_by_kosync(metadata)   -- KOSync's own metadata: nothing added
        local keys = 0
        for _ in pairs(metadata or {}) do keys = keys + 1 end
        return metadata == nil or (keys == 2 and metadata.filename == "a.epub" and metadata.title == "A")
    end

    local kosync = new_kosync(true)
    kosync:updateProgress(true, true)   -- the menu's "Push progress"
    assert(last_mark() == true, "an interactive push must be marked, even without document metadata")
    kosync.settings.send_metadata = true
    kosync:updateProgress(true, true)
    assert(last_mark() == true and sent[#sent].metadata.title == "A",
        "the mark must keep KOSync's own metadata")
    kosync:updateProgress(false, false)   -- the periodic push, Wi-Fi going off
    assert(sent[#sent].metadata and as_sent_by_kosync(sent[#sent].metadata),
        "an automatic push must send KOSync's metadata unchanged")
    kosync.settings.send_metadata = false
    kosync:updateProgress(true, false, true)   -- going to sleep
    assert(sent[#sent].metadata == nil, "an automatic push must send no metadata when KOSync sends none")
    assert(kosync:updateProgress(true, true) == "pushed" and kosync:updateProgress(false, false) == "pushed",
        "a push must answer what KOSync's updateProgress answers")

    -- A failed interactive push is queued unmarked: sent later, it may be older than a position
    -- reported meanwhile, which a deliberate push (dated when it arrives) would outrank.
    failing = true
    kosync.settings.send_metadata = true
    kosync:updateProgress(true, true)
    kosync.settings.send_metadata = false
    kosync:updateProgress(false, false)
    failing = false
    kosync:_onCloseDocument()   -- offline
    assert(#queue == 3 and queue[1].metadata and as_sent_by_kosync(queue[1].metadata),
        "a failed interactive push must be queued with KOSync's own metadata, unmarked")
    local before = #sent
    kosync:drainQueue()
    assert(#sent == before + 3, "the queue must be drained")
    assert(sent[before + 1].metadata and as_sent_by_kosync(sent[before + 1].metadata),
        "a queued interactive push must be sent later unmarked")
    assert(sent[before + 2].metadata == nil, "a queued retry of an automatic push must stay unmarked")
    assert(sent[before + 3].metadata == nil, "closing the book offline must queue an unmarked push")
    kosync:updateProgress(true, true)
    assert(last_mark() == true, "after a failed push, a live interactive push must still be marked")

    offline = true
    kosync:updateProgress(true, true)
    kosync:updateProgress(true, false, true)
    offline = false
    reruns[1]()
    assert(last_mark() == true, "an interactive push rerun once online must be marked")
    reruns[2]()
    assert(sent[#sent].metadata == nil, "an automatic push rerun once online must stay unmarked")

    -- Switching automatic sync off from the menu pushes to keep the place, not one the reader chose.
    kosync.settings.auto_sync = true
    local before_toggle = #sent
    assert(kosync:onKOSyncToggleAutoSync(nil, true) == true, "the toggle must answer as KOSync does")
    assert(#sent == before_toggle + 1 and sent[#sent].metadata == nil,
        "the push made when automatic sync is switched off must not be marked")
    kosync:updateProgress(true, true)
    assert(last_mark() == true, "a menu push after it must be marked again")
    kosync.toggle_fails = true
    assert(not pcall(kosync.onKOSyncToggleAutoSync, kosync, nil, true), "an error in KOSync's toggle must still be raised")
    kosync.toggle_fails = nil
    kosync:updateProgress(true, true)
    assert(last_mark() == true, "after a toggle that raised, the menu's push must be marked again")
    kosync.settings.auto_sync, offline = true, true
    local before_offline = #sent
    kosync:onKOSyncToggleAutoSync(nil, true)
    assert(#sent == before_offline, "switched off offline, KOSync's push must wait to be online")
    offline = false
    reruns[#reruns]()
    assert(#sent == before_offline + 1 and sent[#sent].metadata == nil,
        "switched off offline, that push must not be marked when re-run once online")
    offline = true
    kosync:updateProgress(true, true)
    offline = false
    reruns[#reruns]()
    assert(last_mark() == true, "an offline menu push must still be marked when re-run once online")

    local raising = new_kosync(true)
    raising.getMetadata = function() error("no document") end
    assert(not pcall(raising.updateProgress, raising, true, true), "an error in KOSync's push must still be raised")
    kosync:updateProgress(false, false)
    assert(sent[#sent].metadata == nil, "after an interactive push that raised, automatic pushes must stay unmarked")

    new_kosync(false):updateProgress(true, true)
    assert(sent[#sent].metadata == nil, "with Bridge Sync off, KOSync's pushes must be left alone")
    local switched, switched_reader = new_kosync(true)
    switched_reader.is_enabled = false
    switched:updateProgress(true, true)
    assert(sent[#sent].metadata == nil, "Bridge Sync switched off mid-book must mark nothing")
    local opened_off, opened_off_reader = new_kosync(false)
    opened_off_reader.is_enabled = true
    opened_off:updateProgress(true, true)
    assert(last_mark() == true, "Bridge Sync switched on mid-book must mark the menu's push")

    -- One pass-through wrapper each per session: more pushes and books never stack another.
    local client_wrapper, rerun_wrapper = Client.update_progress, NetworkMgr.willRerunWhenOnline
    assert(client_wrapper ~= raw_update and rerun_wrapper ~= raw_rerun, "both wrappers must be installed by now")
    kosync:updateProgress(true, true)
    local again = new_kosync(true)
    again:updateProgress(true, true)
    again.settings.auto_sync = true
    again:onKOSyncToggleAutoSync(nil, true)
    assert(Client.update_progress == client_wrapper and NetworkMgr.willRerunWhenOnline == rerun_wrapper,
        "more pushes and books must not stack another wrapper")
    BridgeSync:new{ is_enabled = true, ui = {} }:onReaderReady()   -- KOSync not loaded
end

do
    -- KOReader v2026.03 and older: no KOSync:getMetadata, and KOSyncClient:update_progress has no
    -- metadata parameter (username, password, document, progress, percentage, device, device_id,
    -- callback); a push that raises is lost (no queue).
    local sent, errors = {}, {}
    local Client = {}
    function Client:new() return setmetatable({}, { __index = self }) end
    function Client:update_progress(_user, _key, _document, progress, _percentage, _device, _id, callback)
        sent[#sent + 1] = { progress = progress }
        callback(true, 200)
    end
    package.loaded["KOSyncClient"] = Client
    local KOSync = {}
    KOSync.__index = KOSync
    function KOSync:updateProgress(_ensure_networking, _interactive)
        local client = require("KOSyncClient"):new()
        local ok, err = pcall(client.update_progress, client, "reader", "key", "digest", self.progress, 0.5,
            "Kobo", "device-1", function() end)
        if not ok then errors[#errors + 1] = tostring(err) end
    end
    -- A nil progress passes the metadata slot's own check: only the missing getMetadata keeps it untouched.
    for _, case in ipairs({ { progress = "/body/DocFragment[3]/body/p[1].0" }, { progress = 42 }, {} }) do
        local progress = case.progress
        local kosync = setmetatable({ progress = progress }, KOSync)
        BridgeSync:new{ is_enabled = true, ui = { kosync = kosync } }:onReaderReady()
        kosync:updateProgress(true, true)
        kosync:updateProgress(false, false)
        assert(#errors == 0, "KOReader v2026.03's pushes must not fail: " .. tostring(errors[1]))
        assert(sent[#sent - 1].progress == progress and sent[#sent].progress == progress,
            "KOReader v2026.03's pushes must go out as KOSync sends them, progress " .. tostring(progress))
    end
end

do
    -- Another wrapper of KOSyncClient.update_progress, installed on its first use from inside
    -- KOSync:updateProgress, as bookbridge's 2-bookbridge-sync-all.lua (wrapClient) does.
    local sent, seen = {}, 0
    local Client = {}
    function Client:new() return setmetatable({}, { __index = self }) end
    function Client:update_progress(_user, _key, _document, metadata, _progress, _pct, _device, _id, callback)
        sent[#sent + 1] = { metadata = metadata }
        callback(true, 200)
    end
    package.loaded["KOSyncClient"] = Client
    local KOSync = {}
    KOSync.__index = KOSync
    function KOSync:getMetadata() end
    function KOSync:updateProgress(_ensure_networking, _interactive)
        local C = require("KOSyncClient")
        if not C._other_patch then
            local original = C.update_progress
            C._other_patch = true
            C.update_progress = function(...)
                seen = seen + 1
                return original(...)
            end
        end
        local client = C:new()
        pcall(client.update_progress, client, "reader", "key", "digest", self:getMetadata(), "/body/p[1].0", 0.5,
            "Kobo", "device-1", function() end)
    end
    local kosync = setmetatable({}, KOSync)
    BridgeSync:new{ is_enabled = true, ui = { kosync = kosync } }:onReaderReady()
    kosync:updateProgress(true, true)   -- the session's first push is the menu's
    kosync:updateProgress(false, false)
    kosync:updateProgress(true, true)
    assert(seen == 3, "a wrapper installed during an interactive push must see every later push, saw " .. seen)
    assert(sent[1].metadata.deliberate and sent[2].metadata == nil and sent[3].metadata.deliberate,
        "only interactive pushes must be marked")
end

do
    -- A client whose fourth argument is not metadata (a progress string, a page number) is called
    -- exactly as KOSync calls it, even while an interactive push is marked.
    local sent = {}
    local Client = {}
    function Client:new() return setmetatable({}, { __index = self }) end
    function Client:update_progress(_user, _key, _document, progress, _percentage, _device, _id, callback)
        sent[#sent + 1] = progress
        callback(true, 200)
    end
    package.loaded["KOSyncClient"] = Client
    local KOSync = {}
    KOSync.__index = KOSync
    function KOSync:getMetadata() end
    function KOSync:updateProgress(_ensure_networking, _interactive)
        local client = require("KOSyncClient"):new()
        client:update_progress("reader", "key", "digest", self.progress, 0.5, "Kobo", "device-1", function() end)
    end
    for _, progress in ipairs({ "/body/DocFragment[3]/body/p[1].0", 42 }) do
        local kosync = setmetatable({ progress = progress }, KOSync)
        BridgeSync:new{ is_enabled = true, ui = { kosync = kosync } }:onReaderReady()
        local ok, err = pcall(kosync.updateProgress, kosync, true, true)
        assert(ok and sent[#sent] == progress, "a push with no metadata slot must go out untouched: " .. tostring(err))
    end
end

-- The 0.9.17 menu: a "Get books from BookBridge" switch that turns off every
-- library sync, Sync now running every part that is on, and stats on book close.
-- Before it, a reader who gets books another way could only stop automatic
-- downloads, and a closed book's stats waited for the next wake.
do
    local Coordinator = require("bridge_sync_coordinator")
    Coordinator.PRIORITY = Coordinator.PRIORITY or { automatic = 100, manual = 200, lifecycle = 300 }
    local UI = require("ui/uimanager")
    UI.show = UI.show or function() end
    UI.close = UI.close or function() end
    UI.forceRePaint = UI.forceRePaint or function() end
    local InfoMessage = require("ui/widget/infomessage")
    InfoMessage.new = InfoMessage.new or function(_, widget) return widget end
    local Sweep = require("bridge_sweep")
    Sweep.isRunning = Sweep.isRunning or function() return false end

    local function has(list, value)
        for _, item in ipairs(list) do
            if item == value then return true end
        end
        return false
    end
    local function count(list, value)
        local n = 0
        for _, item in ipairs(list) do
            if item == value then n = n + 1 end
        end
        return n
    end

    local function recorder(overrides)
        local sync = BridgeSync:new{
            is_enabled = true, library_sync_enabled = true, manual_only = false,
            auto_sync_on_resume = true, auto_sync_on_network = true, auto_sync_on_close = true,
            session_tracking_enabled = true, auto_sync_stats = true, annotation_sync_enabled = true,
            pending_sessions = {}, pending_annotation_closes = {}, last_stats_sync_time = 0,
            calls = {}, messages = {}, store = {},
            sync_coordinator = { isActiveCancelled = function(self) return self.cancelled == true end },
        }
        local calls = sync.calls
        sync._getStateScalarJSON = function(self, key, default) return self.store[key] or default end
        sync._saveStateScalarJSON = function(self, key, value) self.store[key] = value end
        sync._submitSyncJob = function(_, family, _label, _source, _priority, _silent, action)
            calls[#calls + 1] = "job:" .. family
            return action()
        end
        sync._scheduleTask = function(_, name, _delay, fn)
            calls[#calls + 1] = "task:" .. name
            fn()
        end
        sync.syncFromBridge = function() calls[#calls + 1] = "books"; return true end
        sync._uploadSessions = function() calls[#calls + 1] = "sessions"; return true end
        sync.syncReadingStats = function() calls[#calls + 1] = "stats"; return true end
        sync.syncAnnotations = function() calls[#calls + 1] = "highlights"; return true end
        sync._showMessage = function(self, text) self.messages[#self.messages + 1] = text end
        sync.logInfo = function() end
        sync.logWarn = function() end
        sync.logErr = function() end
        sync._captureAnnotationSnapshot = function() return nil end
        sync.endSession = function() end
        for key, value in pairs(overrides or {}) do sync[key] = value end
        return sync
    end

    -- Closing a book sends stats (and the highlight exchange after them) with library sync off.
    local reader = recorder{ library_sync_enabled = false }
    reader:onCloseDocument()
    assert(not has(reader.calls, "books"), "library sync off: closing a book must not get books")
    assert(has(reader.calls, "stats") and has(reader.calls, "highlights"),
        "closing a book must send stats and highlights with library sync off: " .. table.concat(reader.calls, ","))

    reader = recorder()
    reader:onCloseDocument()
    assert(has(reader.calls, "books") and count(reader.calls, "stats") == 1,
        "library sync on: closing a book gets books and sends stats once: " .. table.concat(reader.calls, ","))

    -- Closing a book asks BookBridge to sync it now, found by the hash KOSync uses,
    -- so the other apps get this position without waiting for the server's quiet period.
    local function closing(overrides)
        local asked = {}
        local sync = recorder{
            server_url = "http://bridge:5758", username = "reader", key = "secret",
            ui = { kosync = { getDocumentDigest = function() return "ABC" end } },
        }
        sync.api = {
            getBookByHashes = function(_, hashes)
                asked[#asked + 1] = "lookup:" .. table.concat(hashes, "+")
                return table.unpack(overrides.lookup or { true, 200, { abs_id = "book-1" } })
            end,
            syncBookNow = function(_, abs_id)
                asked[#asked + 1] = "sync-now:" .. abs_id
                return true, 202
            end,
        }
        for key, value in pairs(overrides.fields or {}) do sync[key] = value end
        if overrides.prepare then overrides.prepare(sync, asked) end
        sync:onCloseDocument()
        return sync, table.concat(asked, ","), asked
    end
    local closed, asked = closing{}
    assert(asked == "lookup:abc,sync-now:book-1" and has(closed.calls, "task:close_sync_now")
        and has(closed.calls, "job:sync_now"), "closing a book must sync it now: " .. asked)
    _, asked = closing{ lookup = { false, 404, "Book not matched" } }
    assert(asked == "lookup:abc", "an unmatched book is not synced: " .. asked)
    -- "Only when I tap Sync now" is about book downloads; the closed book still syncs.
    _, asked = closing{ fields = { manual_only = true, library_sync_enabled = false } }
    assert(asked == "lookup:abc,sync-now:book-1", "a manual-only library still syncs the closed book: " .. asked)
    _, asked = closing{ fields = { is_enabled = false } }
    assert(asked == "", "a disabled Bridge Sync makes no sync-now: " .. asked)

    -- Review (Codex, 2026-12-01): a book closed offline is sent once WiFi connects, after
    -- KOReader's Progress Sync has had time to replay its queued push.
    local network = require("ui/network/manager")
    local saved_connected = network.isConnected
    local close_tasks = {}
    local function run_close_tasks()
        local due = close_tasks
        close_tasks = {}
        for _, callback in pairs(due) do callback() end
    end
    network.isConnected = function() return false end
    local offline, _, offline_asked = closing{
        fields = { library_sync_enabled = false, auto_sync_on_network = false,
                   auto_sync_stats = false, annotation_sync_enabled = false },
        prepare = function(sync)
            sync._scheduleTask = function(_, name, _, callback) close_tasks[name] = callback end
            sync._maybeCheckForPluginUpdate = function() end
        end,
    }
    run_close_tasks()
    assert(#offline_asked == 0, "offline: nothing is sent yet")
    network.isConnected = saved_connected
    offline:onNetworkConnected()
    run_close_tasks()
    assert(table.concat(offline_asked, ",") == "lookup:abc,sync-now:book-1",
        "a book closed offline is synced once WiFi connects: " .. table.concat(offline_asked, ","))

    -- Review (Codex, 2026-12-01): a server error after the lookup keeps the book waiting
    -- for the next connect instead of dropping it.
    local failures = 1
    local flaky, _, flaky_asked = closing{
        fields = { library_sync_enabled = false, auto_sync_on_network = false,
                   auto_sync_stats = false, annotation_sync_enabled = false },
        prepare = function(sync, asked_list)
            sync._scheduleTask = function(_, name, _, callback) close_tasks[name] = callback end
            sync._maybeCheckForPluginUpdate = function() end
            sync.api.syncBookNow = function(_, abs_id)
                asked_list[#asked_list + 1] = "sync-now:" .. abs_id
                if failures > 0 then
                    failures = failures - 1
                    return false, 503, "busy"
                end
                return true, 202
            end
        end,
    }
    run_close_tasks()
    flaky:onNetworkConnected()
    run_close_tasks()
    assert(table.concat(flaky_asked, ",") == "lookup:abc,sync-now:book-1,lookup:abc,sync-now:book-1",
        "a closed book whose sync-now failed is sent again: " .. table.concat(flaky_asked, ","))

    -- Two books closed while another job runs both get a sync-now (one job sends every waiting book).
    local real_coordinator = assert(loadfile(plugin_dir .. "/bridge_sync_coordinator.lua"))():new()
    local finish_manual
    real_coordinator:submit{ family = "sync_all", run = function(done) finish_manual = done end }
    local trapper = require("ui/trapper")
    local saved_wrap = trapper.wrap
    trapper.wrap = function(_, fn) fn() end
    local function close_during_manual(id)
        local _, _, requests = closing{ prepare = function(sync)
            sync.sync_coordinator = real_coordinator
            sync._submitSyncJob = BridgeSync._submitSyncJob
            sync._recordSyncJob = function() end
            sync.ui.kosync.getDocumentDigest = function() return id end
            sync.api.getBookByHashes = function(_, hashes)
                return true, 200, { abs_id = hashes[1] }
            end
        end }
        return requests
    end
    local first_closed = close_during_manual("book-a")
    local second_closed = close_during_manual("book-b")
    finish_manual()
    trapper.wrap = saved_wrap
    local sent = table.concat(first_closed, ",") .. "|" .. table.concat(second_closed, ",")
    assert(sent:find("sync-now:book-a", 1, true) and sent:find("sync-now:book-b", 1, true),
        "two books closed during another job must each get a sync-now: " .. sent)

    -- Wake: stats still go, books do not; with nothing else due, a wake has no work.
    reader = recorder{ library_sync_enabled = false }
    reader:_runScheduledWork(true)
    assert(not has(reader.calls, "books") and has(reader.calls, "stats"),
        "library sync off: a wake sends stats and gets no books: " .. table.concat(reader.calls, ","))
    reader.last_stats_sync_time = os.time()
    assert(reader:_hasWakeWork() == false, "library sync off with stats cooled down: a wake has nothing to do")
    reader.library_sync_enabled = true
    assert(reader:_hasWakeWork() == true, "library sync on: a wake checks for books")

    -- The library-only action says it is off instead of downloading.
    reader = recorder{ library_sync_enabled = false }
    reader:onBridgeSyncSyncBooks()
    assert(#reader.calls == 0 and reader.messages[1]:find("off", 1, true),
        "library sync off: Sync library must not run a library sync")

    -- Sync now: every part that is on, in order, one summary.
    reader = recorder{ pending_sessions = { {} } }
    assert(reader:onBridgeSyncSyncAll() == true)
    assert(table.concat(reader.calls, ",") == "job:sync_all,books,sessions,stats,highlights",
        "Sync now must run books, sessions, stats, highlights: " .. table.concat(reader.calls, ","))
    assert(reader.messages[1]:find("Sync complete.", 1, true) and reader.last_stats_sync_time > 0
        and not reader.sync_all_running, "Sync now must report once and start the stats cooldown")

    reader = recorder{ library_sync_enabled = false }
    reader.syncReadingStats = function() reader.calls[#reader.calls + 1] = "stats"; return false end
    reader:syncAll()
    assert(table.concat(reader.calls, ",") == "stats,highlights",
        "Sync now skips books when off and keeps going after a failed part: " .. table.concat(reader.calls, ","))
    assert(reader.messages[1]:find("Stats & status: failed", 1, true), "a failed part must be named")

    -- Review fixes (Codex, 2026-11-30).
    -- A book sync queued before the switch went off must not download when it runs.
    local gate = BridgeSync:new{ library_sync_enabled = false, messages = {},
        _preflightNetwork = function() error("a switched-off book sync must not reach the network") end,
        _showMessage = function(self, text) self.messages[#self.messages + 1] = text end,
        logInfo = function() end }
    assert(gate:syncFromBridge(false) == true and gate.messages[1]:find("is off", 1, true),
        "a queued book sync must check the switch when it runs")

    -- Suspend cancels Sync now: a step returning afterwards starts no further step.
    reader = recorder()
    reader.syncFromBridge = function()
        reader.calls[#reader.calls + 1] = "books"
        reader.sync_coordinator.cancelled = true
        return false
    end
    assert(reader:syncAll() == false and table.concat(reader.calls, ",") == "books" and not reader.sync_all_running,
        "a cancelled Sync now must stop between steps: " .. table.concat(reader.calls, ","))

    -- Failed downloads are not "done"; the managed folder is redrawn; each part's status is recorded.
    local book_args
    reader = recorder()
    reader.store.last_sync_jobs = { statistics = { family = "statistics", at = 1, success = false } }
    reader.syncFromBridge = function(_, silent, refresh)
        book_args = { silent, refresh }
        reader.last_book_sync_errors = 2
        return true
    end
    reader:syncAll()
    assert(book_args[1] == true and book_args[2] == true, "Sync now must redraw the managed folder")
    assert(reader.messages[1]:find("Sync finished with problems.", 1, true)
        and reader.messages[1]:find("Books: 2 downloads failed", 1, true), reader.messages[1])
    local jobs = reader.store.last_sync_jobs
    assert(jobs.books.success == false and jobs.statistics.success == true and jobs.annotations.success == true,
        "Sync now must record each part, clearing an older stats failure")

    -- A stats job queued behind another one re-checks the cooldown when it runs.
    reader = recorder()
    local queued
    reader._submitSyncJob = function(_, family, _l, _s, _p, _q, action)
        reader.calls[#reader.calls + 1] = "job:" .. family
        queued = action
    end
    assert(reader:_maybeAutoSyncStats("close") == true and queued)
    reader.last_stats_sync_time = os.time()
    queued()
    assert(not has(reader.calls, "stats"), "a stats job must not run again inside the 5-minute cooldown")

    -- While Sync now runs, the library sync's own stats follow-up stays out of its way.
    reader = recorder{ sync_all_running = true }
    assert(reader:_maybeAutoSyncStats("manifest sync") == false and not has(reader.calls, "stats"),
        "Sync now must not queue a second stats sync")

    -- Gesture actions: the old ids stay, Sync now is added.
    local Dispatcher = require("dispatcher")
    local registered = {}
    local register = Dispatcher.registerAction
    Dispatcher.registerAction = function(_, id, action) registered[id] = action end
    BridgeSync:new{}:onDispatcherRegisterActions()
    Dispatcher.registerAction = register
    for _, id in ipairs({ "bridgesync_sync_all", "bridgesync_this_book", "bridgesync_story_so_far", "bridgesync_sync_books", "bridgesync_sync_stats",
            "bridgesync_sync_annotations", "bridgesync_sweep_annotations" }) do
        assert(registered[id], "gesture action missing: " .. id)
    end
    -- Following is listed where the syncs are, and every option of its menu is there.
    for _, id in ipairs({ "follow_audiobook", "follow_go_to_narration", "follow_highlight", "follow_shading",
            "follow_turn_pages", "follow_lead" }) do
        local action = registered["bridgesync_" .. id]
        assert(action and action.general and action.reader and action.title:find("^Bridge Sync: "), "gesture action missing: " .. id)
        assert(action.arg == (follow_toggles[id] and id or nil), "wrong option: " .. id)
    end

    -- The menu: grouped Settings, help on every item, toggles save.
    local plugin = recorder{
        server_url = "", username = "", key = "", download_dir = "/books",
        max_downloads_per_sync = 0, wake_sync_delay_seconds = 30,
        sync_coordinator = { status = function() return { pending_count = 0 } end, isActiveCancelled = function() return false end },
    }
    plugin._saveSettings = function(self) self.saved = (self.saved or 0) + 1 end
    plugin._getStateScalar = function() return nil end
    plugin._pluginVersion = function() return "0.9.17" end
    local root = require("bridge_menu").build(plugin)
    local items = {}
    local function walk(list, path)
        for _, item in ipairs(list) do
            local name = path .. "/" .. (item.text or item.text_func())
            items[name] = item
            assert(item.help_text, "menu item without help: " .. name)
            if item.sub_item_table then walk(item.sub_item_table, name) end
        end
    end
    walk(root.sub_item_table, "")
    for _, name in ipairs({ "/Sync now", "/Settings/Bridge Sync on", "/Settings/Connection/Test connection",
            "/Settings/Library: on/Get books from BookBridge", "/Settings/Library: on/Sync library now",
            "/Settings/Reading stats & status/Send stats automatically",
            "/Settings/Highlights: on/Sweep all highlights", "/Settings/About & updates/Version 0.9.17" }) do
        assert(items[name], "menu item missing: " .. name)
    end
    local wake = items["/Settings/Library: on/Download when the device wakes"]
    assert(wake.enabled_func() == true)
    items["/Settings/Library: on/Get books from BookBridge"].callback()
    assert(plugin.library_sync_enabled == false and plugin.saved == 1, "the library switch must flip and save")
    assert(wake.enabled_func() == false, "download triggers grey out with the library switch off")
    items["/Sync now"].callback()
    assert(plugin.calls[1] == "job:sync_all", "the menu's Sync now must run everything")
end

-- Phase 2: the Sync status page and the This book sheet (0.9.17).
do
    local Pages = require("bridge_pages")
    local now = 1700000000
    local function has_text(text, needle)
        return text:find(needle, 1, true) ~= nil
    end

    -- Status verdicts: set-up first, then a failure, then offline-with-waiting, else all synced.
    local text = Pages.statusText{ configured = false, online = true, jobs = {}, now = now }
    assert(has_text(text, "Not set up yet"), text)
    text = Pages.statusText{ configured = true, online = true, now = now, jobs = {
        books = { at = now - 120, success = true },
        statistics = { at = now - 300, success = false, error = "HTTP 500" },
    } }
    assert(has_text(text, "Stats & status failed 5 min ago.") and has_text(text, "HTTP 500")
        and has_text(text, "  Books: done 2 min ago") and has_text(text, "  Stats & status: failed 5 min ago"), text)
    text = Pages.statusText{ configured = true, online = false, waiting_sessions = 2, waiting_highlights = 1,
        jobs = {}, now = now }
    assert(has_text(text, "Offline: 3 waiting to send"), text)
    text = Pages.statusText{ configured = true, online = true, jobs = { books = { at = now, success = true } }, now = now }
    assert(text:sub(1, 12) == "All synced.\n", text)

    -- This book text: positions, audio clock, who is ahead.
    text = Pages.bookText{ found = true, title = "A Book", device_pct = 0.30, now = now, positions = {
        { name = "BookOrbit", pct = 0.45, updated_at = now - 30 },
        { name = "BookOrbit", audio = true, pct = 0.44, seconds = 3725, updated_at = now - 7200 },
        { name = "KOReader", pct = 0.30, updated_at = now - 90000 },
    } }
    assert(has_text(text, "This device: 30%") and has_text(text, "  BookOrbit: 45% · just now")
        and has_text(text, "  BookOrbit audio: 44% (1:02:05) · 2 h ago")
        and has_text(text, "BookOrbit is ahead of this device (45%)."), text)
    assert(Pages.percent(0.054) == "5.4%" and Pages.percent(1) == "100%")
    text = Pages.bookText{ found = false, device_pct = 0.1, note = "Turn on it." }
    assert(has_text(text, "doesn't know this book yet") and text:sub(-11) == "Turn on it.", text)

    -- The sheet end to end, with the API and the widget stubbed.
    local shown = {}
    local show = Pages.show
    Pages.show = function(title, body, rows) shown[#shown + 1] = { title = title, text = body, rows = rows } end
    local Trapper = require("ui/trapper")
    Trapper.wrap = Trapper.wrap or function(_, fn) fn() end
    local UI = require("ui/uimanager")
    UI.show = UI.show or function() end
    UI.close = UI.close or function() end
    UI.forceRePaint = UI.forceRePaint or function() end
    local InfoMessage = require("ui/widget/infomessage")
    InfoMessage.new = InfoMessage.new or function(_, widget) return widget end

    local events, asked = {}, nil
    local lookup = { true, 200, { title = "A Book", positions = { { name = "BookOrbit", pct = 0.45, updated_at = os.time() } } } }
    local function reader(kosync)
        return BridgeSync:new{
            server_url = "http://192.168.88.200:5758", username = "reader", key = "secret",
            logWarn = function() end,
            api = { getBookByHashes = function(_, hashes) asked = hashes; return table.unpack(lookup) end },
            ui = {
                document = { info = { has_pages = false } },
                rolling = { getLastPercent = function() return 0.30 end },
                kosync = kosync,
                doc_settings = { readSetting = function(_, key) return key == "partial_md5_checksum" and "DEF" or nil end },
                handleEvent = function(_, event) events[#events + 1] = event.name end,
            },
        }
    end
    local function button(page, label)
        for _, row in ipairs(page.rows) do
            for _, item in ipairs(row) do
                if item[1] == label then return item end
            end
        end
    end

    local sheet = reader({ getDocumentDigest = function() return "ABC" end })
    sheet:showThisBook()
    assert(asked[1] == "abc" and asked[2] == "def", "the sheet must ask with KOSync's digest and the partial MD5")
    local page = shown[#shown]
    assert(page.title == "This book" and has_text(page.text, "This device: 30%")
        and has_text(page.text, "BookOrbit is ahead of this device (45%)."), page.text)
    button(page, "Send this position")[2]()
    button(page, "Get BookBridge's position")[2]()
    assert(events[1] == "KOSyncPushProgress" and events[2] == "KOSyncPullProgress",
        "the sheet's buttons must hand positions to KOReader's Progress Sync")

    lookup = { false, 404, "Book not matched" }
    sheet:showThisBook()
    assert(has_text(shown[#shown].text, "doesn't know this book yet"), shown[#shown].text)
    lookup = { false, 500, "HTTP 500" }
    sheet:showThisBook()
    assert(has_text(shown[#shown].text, "Could not reach BookBridge: HTTP 500"), shown[#shown].text)

    lookup = { true, 200, { title = "A Book", positions = {} } }
    sheet = reader(nil)
    sheet:showThisBook()
    page = shown[#shown]
    assert(asked[1] == "def" and #asked == 1, "without KOSync the partial MD5 alone is asked")
    assert(not button(page, "Send this position") and has_text(page.text, "Turn on KOReader's Progress Sync"),
        "without Progress Sync the sheet says so and offers no position buttons")

    -- The status page reads the per-family job record.
    local store = {}
    local status_reader = BridgeSync:new{
        server_url = "http://bridge", username = "u", key = "k", pending_sessions = { {} },
        pending_annotation_closes = {},
        sync_coordinator = { status = function() return { pending_count = 0 } end },
        _getStateScalarJSON = function(_, key, default) return store[key] or default end,
        _saveStateScalarJSON = function(_, key, value) store[key] = value end,
    }
    status_reader:showSyncStatus()
    assert(shown[#shown].title == "Sync status" and has_text(shown[#shown].text, "1 waiting to send."),
        shown[#shown].text)

    -- Every finished job is kept per family, so the page shows each part's last run.
    local Coordinator = dofile(plugin_dir .. "/bridge_sync_coordinator.lua")
    status_reader.sync_coordinator = Coordinator:new()
    status_reader.logErr = function() end
    status_reader:_submitSyncJob("books", "Book sync", "manual", 200, true, function() return true end)
    status_reader:_submitSyncJob("statistics", "Stats", "manual", 200, true, function() return false end)
    assert(store.last_sync_jobs.books.success == true and store.last_sync_jobs.statistics.success == false
        and store.last_sync_job.family == "statistics", "each family's last result must be kept")

    -- This book is in the menu only while a book is open.
    local menu_plugin = BridgeSync:new{ sync_coordinator = { status = function() return { pending_count = 0 } end } }
    local function labels(root)
        local out = {}
        for _, item in ipairs(root.sub_item_table) do out[#out + 1] = item.text or item.text_func() end
        return table.concat(out, ",")
    end
    menu_plugin.ui = {}
    assert(labels(require("bridge_menu").build(menu_plugin)) == "Sync now,Sync status: idle (0 queued),Settings")
    menu_plugin.ui = { document = {} }
    assert(labels(require("bridge_menu").build(menu_plugin)) == "Sync now,This book,Sync status: idle (0 queued),Settings")

    -- Phase 3 (0.9.18): Story so far, fetched only when asked for.
    text = Pages.recapText{ title = "A Book", state = "ready", recap = "Ann left home.", through = 0.42,
        characters = { { name = "Ann", role = "protagonist", description = "Leads.", connections = { "Bo's sister" } },
                       { name = "Bo" } } }
    assert(text == "A Book\n\nUp to 42% of the book\n\nAnn left home.", "the story page holds the story only: " .. text)
    text = Pages.charactersText{ title = "A Book", state = "ready", recap = "Ann left home.", through = 0.42,
        characters = { { name = "Ann", role = "protagonist", description = "Leads.", connections = { "Bo's sister" } },
                       { name = "Bo" } } }
    assert(text == "A Book\n\nUp to 42% of the book\n\nAnn (protagonist)\nLeads.\nBo's sister\n\nBo",
        "the characters page lists people only, a blank line apart: " .. text)
    assert(has_text(Pages.charactersText{ state = "building", building = true }, "Being written"))
    assert(has_text(Pages.charactersText{ state = "building" }, "Not being written right now."))
    assert(Pages.charactersText{ state = "building", characters = { { name = "Cal" } } } == "Cal",
        "a stalled build still lists the characters already known")
    assert(has_text(Pages.charactersText{ state = "ready", recap = "x" }, "No characters yet."))
    assert(Pages.charactersText{ problem = "Offline.", characters = { { name = "Ann" } } } == "Offline.")
    assert(has_text(Pages.charactersText{ state = "off" }, "isn't available"))
    assert(not has_text(Pages.recapText{ state = "ready", recap = "x" }, "Up to"), "no position line without one")
    assert(has_text(Pages.recapText{ state = "building", building = true, recap = "Old." },
        "Old.\n\nThe next part is being written"))
    assert(has_text(Pages.recapText{ state = "building", building = true }, "Being written, check back in a minute."))
    -- A stalled build (failure backoff, or other books first) keeps what is cached and says so.
    assert(has_text(Pages.recapText{ state = "building", building = false, recap = "Old." },
        "Old.\n\nThe next part isn't being written right now."))
    assert(has_text(Pages.recapText{ state = "building", building = false }, "Not being written right now."))
    assert(has_text(Pages.recapText{ state = "not_started" }, "Nothing to recap yet"))
    assert(has_text(Pages.recapText{ state = "off" }, "isn't available"))
    assert(has_text(Pages.recapText{ state = "unavailable" }, "isn't available"))
    assert(Pages.recapText{ problem = "Offline.", characters = { { name = "Ann" } } } == "Offline.",
        "a problem shows alone")

    local recap_answer, recap_asked = { true, 200, { state = "ready", recap = "Ann left home.", through = 0.4,
        characters = { { name = "Ann" } } } }, nil
    local story = reader({ getDocumentDigest = function() return "ABC" end })
    story.api.getBookRecap = function(_, abs_id) recap_asked = abs_id; return table.unpack(recap_answer) end

    lookup = { true, 200, { abs_id = "bookorbit:1", title = "A Book", recap = false, positions = {} } }
    story:showThisBook()
    assert(not button(shown[#shown], "Story so far"), "no Story so far button while the web switch is off")
    assert(recap_asked == nil, "the sheet alone must not fetch a recap")

    lookup = { true, 200, { abs_id = "bookorbit:1", title = "A Book", recap = true, positions = {} } }
    story:showThisBook()
    assert(recap_asked == nil and button(shown[#shown], "Characters"),
        "opening the sheet offers the recap buttons without fetching a recap")
    button(shown[#shown], "Story so far")[2]()
    page = shown[#shown]
    assert(recap_asked == "bookorbit:1" and page.title == "Story so far"
        and has_text(page.text, "A Book\n\nUp to 40% of the book\n\nAnn left home.")
        and not has_text(page.text, "Ann\n"), page.text)
    -- Switching pages reuses the answer: no second request.
    recap_asked = nil
    button(page, "Characters")[2]()
    assert(recap_asked == nil and shown[#shown].title == "Characters" and has_text(shown[#shown].text, "\nAnn"),
        shown[#shown].text)
    button(shown[#shown], "Story so far")[2]()
    assert(recap_asked == nil and shown[#shown].title == "Story so far")
    -- The sheet's Characters button opens the characters page directly.
    story:showThisBook()
    button(shown[#shown], "Characters")[2]()
    assert(recap_asked == "bookorbit:1" and shown[#shown].title == "Characters")
    button(shown[#shown], "Refresh")[2]()
    assert(shown[#shown].title == "Characters", "Refresh keeps the page")

    -- The gesture looks the book up first, then fetches.
    recap_asked = nil
    story:onBridgeSyncStorySoFar()
    assert(recap_asked == "bookorbit:1" and shown[#shown].title == "Story so far", "the gesture must open the recap")
    local messages = {}
    story._showMessage = function(_, message) messages[#messages + 1] = message end
    lookup = { true, 200, { abs_id = "bookorbit:1", title = "A Book", recap = false, positions = {} } }
    recap_asked = nil
    story:onBridgeSyncStorySoFar()
    assert(recap_asked == nil and has_text(messages[#messages], "Story so far is off"), tostring(messages[#messages]))
    lookup = { false, 404, "Book not matched" }
    story:onBridgeSyncStorySoFar()
    assert(has_text(messages[#messages], "doesn't know this book yet"), tostring(messages[#messages]))

    recap_answer = { false, 404, '{"state": "off"}' }
    story:showStorySoFar("bookorbit:1", "A Book")
    assert(has_text(shown[#shown].text, "isn't available"), shown[#shown].text)
    recap_answer = { false, 500, "HTTP 500" }
    story:showStorySoFar("bookorbit:1", "A Book")
    assert(has_text(shown[#shown].text, "Could not reach BookBridge: HTTP 500"), shown[#shown].text)

    Pages.show = show
end

-- "Tell me about updates on wake": a check at most once an hour offers each newer plugin version once.
do
    require("bridge_version").isNewer = dofile(plugin_dir .. "/bridge_version.lua").isNewer
    local ConfirmBox = require("ui/widget/confirmbox")
    local offered = {}
    ConfirmBox.new = function(_, box) offered[#offered + 1] = box.text; return box end
    local UI = require("ui/uimanager")
    UI.show = UI.show or function() end

    local store, submitted = {}, {}
    local remote = "9.9.9"
    local updater = BridgeSync:new{
        path = plugin_dir, server_url = "http://192.168.88.200:5758", username = "u", key = "k",
        is_enabled = true, notify_update_on_wake = true, manual_only = true,
        pending_sessions = {}, pending_annotation_closes = {}, last_stats_sync_time = os.time(),
        logInfo = function() end, logWarn = function() end, logErr = function() end,
        api = { getPluginVersion = function() return true, { version = remote } end },
        _getStateScalar = function(_, key) return store[key] end,
        _saveStateScalar = function(_, key, value) store[key] = value end,
        _maybeUploadPendingSessions = function() end,
        _maybeUploadPendingAnnotationCloses = function() end,
        _maybeAutoSyncStats = function() end,
    }
    updater._submitSyncJob = function(self, family, _label, _source, _priority, _silent, action)
        submitted[#submitted + 1] = family
        return action()
    end

    local function checked_ago(minutes) store.plugin_update_checked_at = os.time() - minutes * 60 end
    local function next_day() checked_ago(25 * 60) end

    assert(updater:_hasWakeWork() == true, "with update notices on and no check yet, a wake has work")
    updater:_runScheduledWork(true)
    assert(submitted[1] == "plugin_update" and #offered == 1 and offered[1]:find("9.9.9", 1, true),
        "the wake check must offer the newer version")
    submitted = {}
    checked_ago(55)
    assert(updater:_hasWakeWork() == false, "checked within the hour: a wake has no update work")
    updater:_runScheduledWork(true)
    assert(#submitted == 0, "the check runs at most once an hour")

    checked_ago(65)
    assert(updater:_hasWakeWork() == true, "an hour after the last check, a wake asks again")
    updater:_runScheduledWork(true)
    assert(#submitted == 1 and #offered == 1, "the same version must be offered only once")
    remote = "9.9.10"
    next_day()
    updater:_runScheduledWork(true)
    assert(#offered == 2 and offered[2]:find("9.9.10", 1, true), "a newer version is offered the next day")
    remote = "9.9.9"
    next_day()
    updater:_runScheduledWork(true)
    remote = "9.9.10"
    next_day()
    updater:_runScheduledWork(true)
    assert(#offered == 2, "a server rolled back and forward must not offer a version twice")
    remote = "9.9.11"
    assert(updater:checkForPluginUpdate(true) == true and #offered == 2,
        "a quiet check without notices never prompts")

    updater.notify_update_on_wake = false
    next_day()
    submitted = {}
    assert(updater:_hasWakeWork() == false, "with update notices off and nothing else due, a wake has no work")
    updater:_runScheduledWork(true)
    assert(#submitted == 0, "update notices off: a wake asks for no update")
    checked_ago(65)
    updater:_maybeCheckForPluginUpdate()
    assert(#submitted == 0, "update notices off: the quiet check stays daily")
    next_day()
    updater:_maybeCheckForPluginUpdate()
    assert(#submitted == 1 and #offered == 2, "update notices off: the daily check asks, without offering")
end

-- "Get books from BookBridge" on upgrade and on a new install.
do
    local function boot(stored)
        for key in pairs(sqlite_values) do sqlite_values[key] = nil end
        for key, value in pairs(stored) do sqlite_values[key] = value end
        local plugin = BridgeSync:new{ path = plugin_dir, ui = { menu = { registerToMainMenu = function() end } } }
        local ok, err = pcall(plugin.init, plugin)
        assert(ok, "init failed: " .. tostring(err))
        return plugin
    end
    local connected = { server_url = "http://bridge:5758", username = "reader", key = "secret" }
    local function with(extra)
        local out = {}
        for key, value in pairs(connected) do out[key] = value end
        for key, value in pairs(extra) do out[key] = value end
        return out
    end

    -- An upgraded device with every download trigger off keeps getting no books.
    local plugin = boot(with{ auto_sync_on_resume = false, auto_sync_on_network = false,
        auto_sync_on_close = false, manual_only = false })
    assert(plugin.library_sync_enabled == false and sqlite_values.library_sync_enabled == false
        and sqlite_values.library_choice_asked == true, "an upgrade with downloads off must start with the switch off")
    -- One that downloaded on close (the old default) or by hand keeps getting books.
    plugin = boot(connected)
    assert(plugin.library_sync_enabled == true and sqlite_values.library_sync_enabled == true,
        "an upgrade that downloaded on close keeps the switch on")
    plugin = boot(with{ auto_sync_on_close = false, manual_only = true })
    assert(plugin.library_sync_enabled == true, "a manual-only device still gets books by hand")
    -- A choice already made is never re-derived, and a device that chose before 0.9.21 is not asked.
    plugin = boot(with{ auto_sync_on_close = false, library_sync_enabled = false })
    assert(plugin.library_sync_enabled == false and plugin.library_choice_asked == true,
        "a switch saved by 0.9.17 to 0.9.20 is a settled choice")
    -- A new install's saved settings mid-setup still get the question.
    plugin = boot(with{ library_sync_enabled = true, library_choice_asked = false })
    assert(plugin.library_choice_asked == false, "a setup still in progress keeps its question")

    -- A new install asks once, when the connection is complete.
    local ConfirmBox = require("ui/widget/confirmbox")
    local new_box = ConfirmBox.new
    local asked = {}
    ConfirmBox.new = function(_, box) asked[#asked + 1] = box; return box end
    plugin = boot({})
    assert(plugin.library_sync_enabled == true and plugin.library_choice_asked == false
        and sqlite_values.library_sync_enabled == nil, "a new install decides nothing before it is set up")
    plugin.server_url, plugin.username = "http://bridge:5758", "reader"
    plugin:_maybeAskLibraryChoice()
    assert(#asked == 0, "no question before the connection is complete")
    plugin.key = "secret"
    plugin:_maybeAskLibraryChoice()
    assert(#asked == 1 and asked[1].text:find("Get books from BookBridge?", 1, true))
    asked[1].cancel_callback()
    assert(plugin.library_sync_enabled == false and sqlite_values.library_sync_enabled == false
        and sqlite_values.library_choice_asked == true, "No must turn the switch off and be kept")
    plugin:_maybeAskLibraryChoice()
    assert(#asked == 1, "the question is asked once")
    plugin = boot({})
    plugin.server_url, plugin.username, plugin.key = "http://bridge:5758", "reader", "secret"
    plugin:_maybeAskLibraryChoice()
    asked[2].ok_callback()
    assert(plugin.library_sync_enabled == true and sqlite_values.library_choice_asked == true)
    ConfirmBox.new = new_box

    -- Typing a connection field in the menu is what triggers the question.
    local hooked = BridgeSync:new{ server_url = "http://bridge:5758", username = "reader", key = "",
        pending_sessions = {}, pending_annotation_closes = {}, download_dir = "/books", max_downloads_per_sync = 0,
        wake_sync_delay_seconds = 30,
        sync_coordinator = { status = function() return { pending_count = 0 } end } }
    hooked._promptForSetting = function(_, _title, _current, _hint, on_save, _password, after_save)
        on_save("secret")
        after_save()
    end
    hooked._saveSettings = function() end
    hooked._refreshMenu = function() end
    hooked._getStateScalar = function() return nil end
    hooked._maybeAskLibraryChoice = function(self) self.choice_offered = self.key end
    local settings_menu
    for _, item in ipairs(require("bridge_menu").build(hooked).sub_item_table) do
        if item.text == "Settings" then settings_menu = item.sub_item_table end
    end
    local function settings_item(label)
        for _, group in ipairs(settings_menu) do
            for _, item in ipairs(group.sub_item_table or {}) do
                if item.text == label or (item.text_func and item.text_func() == label) then return item end
            end
        end
    end
    settings_item("Max downloads per sync: unlimited").callback()
    assert(hooked.choice_offered == nil, "only the connection fields offer the library choice")
    settings_item("Key: not set").callback()
    assert(hooked.choice_offered == "secret", "saving the key must offer the library choice")
    hooked.library_choice_asked = false
    settings_item("Get books from BookBridge").callback()
    assert(hooked.library_choice_asked == true, "turning the switch by hand answers the question")
end

print("BridgeSync Lua init regression test passed")
