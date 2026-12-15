-- Executable coverage for bridge_collections.lua: the Calibre inbox index, the
-- path resolution of the bridge's collections, and the parse cache handoff.

local plugin_dir = assert(arg[1], "plugin directory argument required")
package.path = plugin_dir .. "/?.lua;" .. package.path

-- file path -> JSON text; paths in `on_disk` exist as files.
local texts, on_disk, stamps = {}, {}, {}
local parses = 0

-- The fake decoder maps a known text to a table; anything else is invalid JSON.
local decoded = {}
package.preload["json"] = function()
    return {
        decode = function(text)
            parses = parses + 1
            local value = decoded[text]
            if value == nil then error("invalid json") end
            return value
        end,
    }
end
package.preload["libs/libkoreader-lfs"] = function()
    return {
        attributes = function(path, attr)
            if texts[path] then
                if attr == "mode" then return "file" end
                return stamps[path] or 1
            end
            if on_disk[path] and attr == "mode" then return "file" end
            return nil
        end,
    }
end

local real_open = io.open
io.open = function(path, mode)
    if texts[path] then
        local text = texts[path]
        return { read = function() return text end, close = function() end }
    end
    return real_open(path, mode)
end

local Collections = require("bridge_collections")

local function reset()
    texts, on_disk, stamps, decoded = {}, {}, {}, {}
end

local function expect(condition, message) assert(condition, message) end

-- Both file names are read; the plain one wins, the dotted one is the fallback.
reset()
texts["/inbox/metadata.calibre"] = "plain"
decoded["plain"] = { { uuid = "AAA-1", lpath = "Author/Book.epub" } }
on_disk["/inbox/Author/Book.epub"] = true
expect(Collections.calibreIndex("/inbox/")["aaa-1"] == "/inbox/Author/Book.epub", "plain file, lower-cased uuid, trailing slash stripped")

reset()
texts["/inbox/.metadata.calibre"] = "dotted"
decoded["dotted"] = { { uuid = "bbb-2", lpath = "B.epub" } }
on_disk["/inbox/B.epub"] = true
expect(Collections.calibreIndex("/inbox")["bbb-2"] == "/inbox/B.epub", "dotted file is the fallback")

-- No inbox or no metadata file gives an empty index; an unreadable file gives
-- nil (keep current collections), or its last good read when there is one.
reset()
expect(next(Collections.calibreIndex("/none")) == nil, "missing file")
expect(next(Collections.calibreIndex(nil)) == nil and next(Collections.calibreIndex("")) == nil, "no inbox directory")
texts["/bad/metadata.calibre"] = "garbage"
expect(Collections.calibreIndex("/bad") == nil, "bad JSON")
texts["/text/metadata.calibre"] = "notalist"
decoded["notalist"] = "text"
expect(Collections.calibreIndex("/text") == nil, "non-list JSON")
texts["/obj/metadata.calibre"] = "object"
decoded["object"] = { error = "busy" }
expect(Collections.calibreIndex("/obj") == nil, "a JSON object is not a book list")
texts["/empty/metadata.calibre"] = "emptylist"
decoded["emptylist"] = {}
expect(next(Collections.calibreIndex("/empty")) == nil, "an empty list is an empty library")
texts["/torn/metadata.calibre"] = "good"
decoded["good"] = { { uuid = "kept", lpath = "kept.epub" } }
on_disk["/torn/kept.epub"] = true
expect(Collections.calibreIndex("/torn")["kept"] == "/torn/kept.epub", "good read")
texts["/torn/metadata.calibre"] = "garbage"
stamps["/torn/metadata.calibre"] = 2
expect((Collections.calibreIndex("/torn") or {})["kept"] == "/torn/kept.epub", "a torn rewrite serves the last good read")

-- Entries without lpath or uuid, or whose file is gone, are skipped.
reset()
texts["/mix/metadata.calibre"] = "mixed"
decoded["mixed"] = {
    { uuid = "no-lpath" },
    { lpath = "no-uuid.epub" },
    { uuid = "gone", lpath = "gone.epub" },
    { uuid = "here", lpath = "here.epub" },
    "junk",
}
on_disk["/mix/here.epub"] = true
on_disk["/mix/no-uuid.epub"] = true
local index = Collections.calibreIndex("/mix")
expect(index["here"] == "/mix/here.epub", "present book indexed")
expect(index["gone"] == nil and index["no-lpath"] == nil, "missing lpath and absent file skipped")

-- An unchanged metadata.calibre is not parsed again; a changed one is.
reset()
texts["/cache/metadata.calibre"] = "c1"
decoded["c1"] = { { uuid = "u", lpath = "u.epub" } }
on_disk["/cache/u.epub"] = true
parses = 0
Collections.calibreIndex("/cache")
Collections.calibreIndex("/cache")
expect(parses == 1, "repeated calls reuse the parsed file")
stamps["/cache/metadata.calibre"] = 2
Collections.calibreIndex("/cache")
expect(parses == 2, "a changed file is parsed again")

-- Resolution merges hash and uuid hits per path, de-duplicated, order kept.
local by_path = Collections.shelvesByPath(
    { by_hash = { ABC = { "Next", "Cozy" }, nohit = { "X" }, bad = "str" },
      by_uuid = { ["UU-1"] = { "Cozy", "Fav" }, ["other"] = { "Y" } } },
    { abc = "/b/a.epub" },
    { ["uu-1"] = "/b/a.epub" })
expect(#by_path["/b/a.epub"] == 3, "merged and de-duplicated")
expect(by_path["/b/a.epub"][1] == "Next" and by_path["/b/a.epub"][2] == "Cozy" and by_path["/b/a.epub"][3] == "Fav", "order kept")
expect(next(by_path, "/b/a.epub") == nil, "unmatched keys ignored")
expect(next(Collections.shelvesByPath("garbage", {}, {})) == nil, "non-table response")
expect(next(Collections.shelvesByPath({ by_hash = { abc = { 1, {}, "" } } }, { abc = "/p" }, {})) == nil, "garbage names ignored")

-- Managed books resolve by abs_id, whatever their file hash, when the file exists.
on_disk["/m/managed.epub"] = true
local managed = Collections.shelvesByPath(
    { by_abs_id = { ["abs-1"] = { "Next" }, ["abs-2"] = { "Gone" } } }, {}, {},
    { ["abs-1"] = { local_path = "/m/managed.epub" }, ["abs-2"] = { local_path = "/m/missing.epub" } })
expect(managed["/m/managed.epub"] and managed["/m/managed.epub"][1] == "Next", "managed book by abs_id")
expect(managed["/m/missing.epub"] == nil, "managed file not on disk skipped")
expect(next(Collections.shelvesByPath({ by_abs_id = { ["abs-1"] = { "Next" } } }, {}, {})) == nil, "no items, no abs_id hits")

-- A hash held in several places puts every copy in its collections.
local multi = Collections.shelvesByPath({ by_hash = { H = { "Owned" } } }, { h = { "/one.epub", "/two.epub" } }, {}, {})
expect(multi["/one.epub"][1] == "Owned" and multi["/two.epub"][1] == "Owned", "every copy of a hash")

-- A parse made in the forked child is adopted by the parent: the next sync
-- does not parse an unchanged file again, and a torn rewrite serves it.
reset()
texts["/hand/metadata.calibre"] = "h1"
decoded["h1"] = { { uuid = "h", lpath = "h.epub" } }
on_disk["/hand/h.epub"] = true
Collections.calibreIndex("/hand")
local snapshot = {}
for file, entry in pairs(Collections.cacheSnapshot()) do snapshot[file] = entry end
local cache = Collections.cacheSnapshot()
for file in pairs(snapshot) do cache[file] = nil end -- the parent never saw the child's parse
Collections.restoreCache({ ["/junk"] = "x", ["/half"] = { stamp = 1, index = {} } })
expect(cache["/junk"] == nil and cache["/half"] == nil, "malformed cache entries are ignored")
Collections.restoreCache(snapshot)
parses = 0
expect(Collections.calibreIndex("/hand")["h"] == "/hand/h.epub" and parses == 0, "the adopted parse is reused")
texts["/hand/metadata.calibre"] = "garbage"
stamps["/hand/metadata.calibre"] = 3
expect((Collections.calibreIndex("/hand") or {})["h"] == "/hand/h.epub", "and serves a torn rewrite")

io.open = real_open
print("BridgeSync collections tests passed")
