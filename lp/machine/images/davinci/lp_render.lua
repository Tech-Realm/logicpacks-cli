-- lp_render: build a timeline from every clip in the job's input folder and render it (DaVinci Resolve free, in-app).
-- Job file /work/resolve/job.txt: line 1 = input dir, line 2 = output dir. Result: /work/resolve/result.txt
local JOB, RES = "/work/resolve/job.txt", "/work/resolve/result.txt"
local function rd(p)
  if io and io.open then local f = io.open(p, "r"); if f then local s = f:read("*a"); f:close(); return s end end
  if bmd and bmd.readfile then local ok, s = pcall(bmd.readfile, p); if ok then return s end end
end
local function wr(p, s)
  if io and io.open then local f = io.open(p, "w"); if f then f:write(s); f:close(); return end end
  bmd.writefile(p, s)
end
local function main()
  local job = rd(JOB) or ""
  local indir, outdir = job:match("([^\n]+)\n([^\n]+)")
  if not indir then return "error: bad job file" end
  local resolve = Resolve()
  local pm = resolve:GetProjectManager()
  local name = "lp_" .. tostring(math.random(100000, 999999))
  local proj = pm:CreateProject(name)
  if not proj then return "error: CreateProject failed" end
  local ms = resolve:GetMediaStorage()
  local items = ms:AddItemListToMediaPool(indir)
  if not items or #items == 0 then return "error: no media imported from " .. indir end
  local mp = proj:GetMediaPool()
  local tl = mp:CreateTimelineFromClips("lp_timeline", items)
  if not tl then return "error: CreateTimelineFromClips failed" end
  proj:SetCurrentTimeline(tl)
  local codecs = proj:GetRenderCodecs("mov") or {}
  local pick
  for desc, key in pairs(codecs) do if tostring(key):find("DNxHR") or tostring(desc):find("DNxHR HQ") then pick = key end end
  if not pick then for _, key in pairs(codecs) do pick = key; break end end
  proj:SetCurrentRenderFormatAndCodec("mov", pick)
  proj:SetRenderSettings({SelectAllFrames = true, TargetDir = outdir, CustomName = "lp_render"})
  local jid = proj:AddRenderJob()
  if not jid then return "error: AddRenderJob failed" end
  local t0 = os and os.time and os.time() or 0
  proj:StartRendering(jid)
  while proj:IsRenderingInProgress() do bmd.wait(1) end
  local st = proj:GetRenderJobStatus(jid) or {}
  return string.format("ok status=%s completion=%s codec=%s clips=%d seconds=%s",
    tostring(st.JobStatus), tostring(st.CompletionPercentage), tostring(pick), #items, tostring((os and os.time and os.time() or 0) - t0))
end
local ok, res = pcall(main)
wr(RES, ok and res or ("error: " .. tostring(res)))
