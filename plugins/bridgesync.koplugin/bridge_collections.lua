--- Resolve the bridge's collections to files on this device: by Calibre uuid
-- (the KOReader Calibre plugin's metadata.calibre) and by content hash.
local json = require("json")
local lfs = require("libs/libkoreader-lfs")

local Collections = {}

local parsed_cache = {} -- file path -> { stamp = "mtime:size", index = {...} }

-- false when the file is absent; nil when it exists but cannot be read and no
-- earlier read of it is cached (Calibre may be rewriting it mid-transfer).
local function readIndex(file, inbox)
    local mode = lfs.attributes(file, "mode")
    if mode ~= "file" then return false end
    local stamp = tostring(lfs.attributes(file, "modification")) .. ":" .. tostring(lfs.attributes(file, "size"))
    local cached = parsed_cache[file]
    if cached and cached.stamp == stamp then return cached.index end

    local handle = io.open(file, "rb")
    if not handle then return cached and cached.index end
    local text = handle:read("*a")
    handle:close()
    local ok, entries = pcall(json.decode, text or "")
    if not ok or type(entries) ~= "table" then return cached and cached.index end

    local index = {}
    for _, entry in ipairs(entries) do
        if type(entry) == "table" and type(entry.uuid) == "string" and type(entry.lpath) == "string" then
            local path = inbox .. "/" .. entry.lpath
            if lfs.attributes(path, "mode") == "file" then
                index[entry.uuid:lower()] = path
            end
        end
    end
    parsed_cache[file] = { stamp = stamp, index = index }
    return index
end

--- {lower(uuid) = path} for the Calibre inbox's books that exist on disk; {} with
-- no inbox or no metadata file, nil when the metadata file is unreadable.
function Collections.calibreIndex(inbox_dir)
    if type(inbox_dir) ~= "string" or inbox_dir == "" then return {} end
    local inbox = inbox_dir:gsub("/+$", "")
    local index = readIndex(inbox .. "/metadata.calibre", inbox)
    if index == false then
        index = readIndex(inbox .. "/.metadata.calibre", inbox)
    end
    if index == false then return {} end
    return index
end

local function addNames(by_path, path, names)
    if type(names) ~= "table" then return end
    local list = by_path[path]
    for _, name in ipairs(names) do
        if type(name) == "string" and name ~= "" then
            list = list or {}
            by_path[path] = list
            local seen = false
            for _, existing in ipairs(list) do
                if existing == name then seen = true break end
            end
            if not seen then list[#list + 1] = name end
        end
    end
end

--- {path = {names}} from the bridge response, the managed items (abs_id -> entry
-- with local_path), the hash index (hash -> path or list of paths) and the uuid index.
function Collections.shelvesByPath(response, hash_index, uuid_index, items)
    local by_path = {}
    if type(response) ~= "table" then return by_path end
    if type(response.by_abs_id) == "table" and type(items) == "table" then
        for abs_id, entry in pairs(items) do
            local path = type(entry) == "table" and entry.local_path
            if type(path) == "string" and lfs.attributes(path, "mode") == "file" then
                addNames(by_path, path, response.by_abs_id[abs_id])
            end
        end
    end
    if type(response.by_hash) == "table" then
        for md5, names in pairs(response.by_hash) do
            local target = type(md5) == "string" and hash_index and hash_index[md5:lower()]
            if type(target) == "string" then
                addNames(by_path, target, names)
            elseif type(target) == "table" then
                for _, path in ipairs(target) do addNames(by_path, path, names) end
            end
        end
    end
    if type(response.by_uuid) == "table" then
        for uuid, names in pairs(response.by_uuid) do
            local path = type(uuid) == "string" and uuid_index and uuid_index[uuid:lower()]
            if path then addNames(by_path, path, names) end
        end
    end
    return by_path
end

-- Length-prefixed, so no path or name can mimic a separator.
local function field(text)
    return #text .. ":" .. text
end

--- A deterministic string for {path = {names}}; name order within a path does not matter.
function Collections.fingerprint(shelves_by_path)
    local paths = {}
    for path in pairs(shelves_by_path or {}) do paths[#paths + 1] = path end
    table.sort(paths)
    local parts = {}
    for _, path in ipairs(paths) do
        local names = {}
        for i, name in ipairs(shelves_by_path[path]) do names[i] = field(name) end
        table.sort(names)
        parts[#parts + 1] = field(path) .. #names .. ";" .. table.concat(names)
    end
    return table.concat(parts)
end

return Collections
