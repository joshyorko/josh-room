local api = vim.api
local fd = assert(tonumber(vim.env.JOSH_ROOM_EDIT_FD))
local initial_path = vim.env.JOSH_ROOM_EDIT_PATH or ""
vim.env.JOSH_ROOM_EDIT_FD = nil
vim.env.JOSH_ROOM_EDIT_PATH = nil

vim.o.modeline = false
vim.o.swapfile = false
vim.o.undofile = false
vim.o.backup = false
vim.o.writebackup = false
vim.o.hidden = true
if vim.v.servername ~= "" then
  vim.fn.serverstop(vim.v.servername)
end

local channel = assert(vim.uv.new_pipe(false))
channel:open(fd)
local chunks, done, closed = {}, false, false
channel:read_start(function(err, data)
  if err or not data then
    closed = true
    return
  end
  chunks[#chunks + 1] = data
  done = data:sub(-1) == "\n"
end)

local busy = false
local function request(message)
  if busy or closed then
    error("Room editor connection unavailable", 0)
  end
  busy = true
  chunks, done = {}, false
  channel:write(vim.json.encode(message) .. "\n")
  local completed = vim.wait(310000, function() return done or closed end)
  busy = false
  if not completed or not done then
    channel:close()
    closed = true
    error("Room editor connection closed", 0)
  end
  local response = vim.json.decode(table.concat(chunks))
  if not response.ok then
    error(response.error, 0)
  end
  return response
end

local buffers = {}
local function open_file(path)
  local buffer = buffers[path]
  if buffer and api.nvim_buf_is_valid(buffer) then
    api.nvim_set_current_buf(buffer)
    return
  end
  local text = request({ action = "open", path = path }).text
  local eol = text:sub(-1) == "\n"
  local crlf = text:find("\r\n", 1, true) and not text:gsub("\r\n", ""):find("[\r\n]")
  if crlf then
    text = text:gsub("\r\n", "\n")
  end
  if eol then
    text = text:sub(1, -2)
  end
  buffer = api.nvim_create_buf(true, false)
  buffers[path] = buffer
  api.nvim_buf_set_name(buffer, "room:/" .. path)
  local options = vim.bo[buffer]
  options.buftype = "acwrite"
  options.bufhidden = "hide"
  options.fileformat = crlf and "dos" or "unix"
  options.endofline = eol
  options.fixendofline = false
  options.filetype = vim.filetype.match({ filename = path, buf = buffer }) or ""
  api.nvim_buf_set_lines(buffer, 0, -1, true, vim.split(text, "\n", { plain = true }))
  options.modified = false
  api.nvim_create_autocmd("BufWriteCmd", {
    buffer = buffer,
    callback = function()
      local newline = options.fileformat == "dos" and "\r\n" or "\n"
      local content = table.concat(api.nvim_buf_get_lines(buffer, 0, -1, true), newline)
      local changed_at = api.nvim_buf_get_changedtick(buffer)
      if options.endofline then
        content = content .. newline
      end
      request({ action = "save", path = path, text = content })
      if api.nvim_buf_get_changedtick(buffer) == changed_at then
        options.modified = false
      end
      api.nvim_echo({ { "Encrypted draft saved to Room storage" } }, false, {})
    end,
  })
  api.nvim_set_current_buf(buffer)
end

local function browse(path, offset)
  local result = request({ action = "browse", path = path, offset = offset })
  local choices = {}
  if path ~= "." then
    choices[#choices + 1] = { name = "../", parent = true }
  end
  for _, entry in ipairs(result.entries) do
    if entry.type == "dir" or entry.type == "file" then
      choices[#choices + 1] = entry
    end
  end
  if type(result.next_offset) == "number" then
    choices[#choices + 1] = { name = "Next page", offset = result.next_offset }
  end
  vim.ui.select(choices, {
    prompt = "Select a Room entry in " .. path,
    format_item = function(entry)
      return entry.name .. (entry.type == "dir" and "/" or "")
    end,
  }, function(entry)
    if not entry then return end
    local selected = path == "." and entry.name or path .. "/" .. entry.name
    if entry.parent then
      browse(path:match("^(.*)/[^/]+$") or ".", 0)
    elseif entry.offset then
      browse(path, entry.offset)
    elseif entry.type == "dir" then
      browse(selected, 0)
    else
      local ok, message = pcall(open_file, selected)
      if not ok then
        vim.notify(tostring(message), vim.log.levels.ERROR)
      end
    end
  end)
end

api.nvim_create_user_command("RoomOpen", function(args) open_file(args.args) end, { nargs = 1 })
api.nvim_create_user_command("RoomBrowse", function(args)
  browse(args.args ~= "" and args.args or ".", 0)
end, { nargs = "?" })

if initial_path == "" then
  vim.schedule(function()
    local ok, message = pcall(browse, ".", 0)
    if not ok then
      vim.notify(tostring(message), vim.log.levels.ERROR)
    end
  end)
else
  local ok, error_message = pcall(open_file, initial_path)
  if not ok then
    io.stderr:write(tostring(error_message) .. "\n")
    vim.cmd.cquit()
  end
end
