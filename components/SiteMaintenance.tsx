"use client";

import { useCallback, useEffect, useState } from "react";

const categories = {
  database: "网站数据库", uploads: "公开上传资源", private: "私有附件",
  source: "网站源代码", runtime: "部署与敏感配置",
  integrations: "可移植外部服务凭据",
};
type Category = keyof typeof categories;
const all: Category[] = ["database", "uploads", "private", "source", "runtime"];
const live = all.slice(0, 3);
const statuses: Record<string, string> = {
  queued: "排队中", running: "执行中", completed: "已完成", failed: "失败", cancelled: "已取消", uploading: "上传中",
};
const kinds: Record<string, string> = { backup: "备份", upload: "导入", verify: "校验", restore: "恢复", export: "公开资源导出" };
type Job = {
  id: string; kind: string; status: string; name: string; size?: number; bytes: number; files: number; step: string;
  created: number; finished: number | null; groups: Category[]; version?: string; integrity?: string; encrypted: boolean;
  manifest?: Record<string, unknown>; report?: { restored: Category[]; skipped: Category[]; manual: string[] };
  events: { time: number; step: string }[];
};
type Schedule = { frequency: string; time: string; keep: number };
type State = { jobs: Job[]; free: number; used: number; schedule: Schedule; configured_key: boolean; target: Record<string, string> };
const dateFormat = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "medium" });
function bytes(size: number) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  const index = size > 0 ? Math.min(4, Math.floor(Math.log(size) / Math.log(1024))) : 0;
  return `${(size / 1024 ** index).toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[index]}`;
}

function checkboxes(selected: Category[], set: (value: Category[]) => void, options: Category[]) {
  return options.map((group) => <label key={group}><input type="checkbox" checked={selected.includes(group)}
    onChange={(event) => set(event.target.checked ? [...selected, group] : selected.filter((entry) => entry !== group))} />
    {categories[group]}</label>);
}

async function maintenanceRequest(prefix: string, token: string, setupToken: string, path = "", init: RequestInit = {}) {
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (setupToken) headers.set("X-Setup-Token", setupToken);
  const response = await fetch(prefix + path, { ...init, headers, cache: "no-store" });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `请求失败（${response.status}）`);
  return data;
}

function json(body: object): RequestInit {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

export function BackupPanel({ token = "", setupToken = "", onRestored }: {
  token?: string; setupToken?: string; onRestored?: () => void;
}) {
  const setup = Boolean(setupToken);
  const prefix = setup ? "/api/setup" : "/api/admin/backups";
  const request = useCallback((path = "", init?: RequestInit) =>
    maintenanceRequest(prefix, token, setupToken, path, init), [prefix, token, setupToken]);
  const [state, setState] = useState<State | null>(null);
  const [schedule, setSchedule] = useState<Schedule | null>(null);
  const [password, setPassword] = useState("");
  const [key, setKey] = useState("");
  const [groups, setGroups] = useState<Category[]>(all);
  const [restoreGroups, setRestoreGroups] = useState<Category[]>(live);
  const [confirm, setConfirm] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [restore, setRestore] = useState<Job | null>(null);
  const [publicFile, setPublicFile] = useState("");
  const [trackedRestore, setTrackedRestore] = useState<Job | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [upload, setUpload] = useState({ offset: 0, size: 0 });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    const next: State = await request(setup ? "/jobs" : "");
    setState(next);
    setSchedule((current) => current || next.schedule);
  }, [request, setup]);

  useEffect(() => {
    const poll = () => {
      void refresh().catch((reason: Error) => { if (!trackedRestore) setError(reason.message); });
      if (trackedRestore && ["queued", "running"].includes(trackedRestore.status)) {
        void request(`/job/${trackedRestore.id}`).then(setTrackedRestore).catch(() => undefined);
      }
    };
    poll();
    const timer = window.setInterval(poll, 2000);
    return () => window.clearInterval(timer);
  }, [refresh, request, trackedRestore?.id, trackedRestore?.status]);

  const execute = async (work: () => Promise<void>) => {
    setBusy(true); setError(""); setNotice("");
    try { await work(); } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作失败");
    } finally { setBusy(false); }
  };
  const post = (path: string, options: object = {}) => request(path, json({ password, key, ...options }));
  const action = (path: string, options: object = {}) => execute(async () => {
    await post(path, options);
    await refresh();
  });
  const sendFile = () => execute(async () => {
    if (!file) return;
    const pending = state?.jobs.find((job) => job.status === "uploading");
    if (pending && pending.size !== file.size) throw new Error("与等待续传的文件大小不同，请重新选择或删除旧任务");
    const started: Job = pending || await post("/upload", { size: file.size });
    let offset = (await request(`/job/${started.id}`) as Job).bytes;
    setUpload({ offset, size: file.size });
    while (offset < file.size) {
      const chunk = file.slice(offset, offset + 4 * 1024 ** 2);
      const result: Job = await request(`/upload/${started.id}`, {
        method: "PUT", headers: { "X-Upload-Offset": String(offset) }, body: chunk,
      });
      offset = result.bytes;
      setUpload({ offset, size: file.size });
    }
    setNotice("上传完成，可以校验备份。");
    setFile(null);
    await refresh();
  });

  return <section className="admin-maintenance" aria-label="备份与恢复">
    {!setup && <header className="admin-maintenance-heading"><div><h2>网站备份</h2>
      {state && <p>可用空间 {bytes(state.free)} · 备份文件占用 {bytes(state.used)}</p>}</div></header>}
    <div className="admin-maintenance-grid">
      {!setup && <label>当前管理员密码<input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} /></label>}
      <label>独立恢复密钥<input type="password" autoComplete="off" maxLength={64} value={key} onChange={(event) => setKey(event.target.value)}
        placeholder={state?.configured_key && !setup ? "留空使用服务器备份密钥" : "64 位十六进制密钥"} /></label>
    </div>
    {!setup && <>
      <p>密钥需保存在备份之外。关闭页面后，服务器继续执行已提交的备份任务。</p>
      <fieldset><legend>自定义备份内容</legend>{checkboxes(groups, setGroups, all)}</fieldset>
      <div className="admin-maintenance-actions">
        <button disabled={busy} onClick={() => void action("/backup", { groups: all })}>创建完全备份</button>
        <button disabled={busy || !groups.length} onClick={() => void action("/backup", { groups })}>按所选分类备份</button>
      </div>
    </>}
    <h3>上传本地备份</h3>
    <div className="admin-maintenance-actions">
      <input aria-label="选择本地备份" type="file" accept=".into,application/octet-stream" onChange={(event) => setFile(event.target.files?.[0] || null)} />
      <button disabled={busy || !file} onClick={() => void sendFile()}>上传或继续上传</button>
    </div>
    {upload.size > 0 && <label className="admin-maintenance-progress">已上传 {bytes(upload.offset)} / {bytes(upload.size)}
      <progress max={upload.size} value={upload.offset} /></label>}
    {!setup && schedule && <details><summary>自动备份</summary>
      <div className="admin-maintenance-grid">
        <label>执行频率<select value={schedule.frequency} onChange={(event) => setSchedule({ ...schedule, frequency: event.target.value })}>
          <option value="off">关闭</option><option value="daily">每日</option><option value="weekly">每周</option><option value="monthly">每月</option>
        </select></label>
        <label>执行时间（北京时间）<input type="time" value={schedule.time} onChange={(event) => setSchedule({ ...schedule, time: event.target.value })} /></label>
        <label>保留自动备份数量<input type="number" min={1} max={90} value={schedule.keep}
          onChange={(event) => setSchedule({ ...schedule, keep: Number(event.target.value) })} /></label>
      </div>
      <button disabled={busy} onClick={() => void action("/schedule", schedule)}>保存自动备份设置</button>
    </details>}
    {restore && <section className="admin-maintenance-confirm" aria-label="确认恢复">
      <h3>恢复 {restore.name}</h3>
      <p>{setup ? "将恢复旧站数据库、管理员账户和全部上传资源。" : "服务器会先保留当前数据库和资源的加密备份，再替换所选内容并使旧会话失效。"}</p>
      <fieldset><legend>选择恢复内容</legend>{checkboxes(restoreGroups, setRestoreGroups, [
        ...(!setup ? live.filter((group) => restore.groups.includes(group)) : []),
        ...(restore.groups.includes("runtime") ? ["integrations" as const] : []),
      ])}</fieldset>
      <p>部署路径和外部服务仍使用当前服务器的设置。</p>
      <label>输入「恢复」确认<input value={confirm} onChange={(event) => setConfirm(event.target.value)} /></label>
      <div className="admin-maintenance-actions">
        <button disabled={busy || confirm !== "恢复" || !restoreGroups.length} onClick={() => void execute(async () => {
          const job: Job = await post("/restore", { id: restore.id, groups: restoreGroups });
          setTrackedRestore(job); setRestore(null); setConfirm("");
          if (!setup) setNotice("已提交恢复。数据切换期间请等待，完成后使用恢复后的管理员账户重新登录。");
        })}>执行恢复</button>
        <button onClick={() => setRestore(null)}>返回</button>
      </div>
    </section>}
    {trackedRestore && <p role="status">恢复任务 · {trackedRestore.step}
      {trackedRestore.status === "completed" && setup && <button onClick={onRestored}>进入管理员登录</button>}</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <div className="admin-maintenance-heading"><h3>任务与备份记录</h3>
      {Boolean(selected.length) && <button disabled={busy} onClick={() => {
        if (window.confirm(`删除选中的 ${selected.length} 项备份或记录？`)) {
          void execute(async () => { await post("/delete", { ids: selected }); setSelected([]); await refresh(); });
        }
      }}>删除所选</button>}</div>
    {state && !state.jobs.length && <p>暂无备份任务。</p>}
    {state && <div className="admin-maintenance-jobs">{state.jobs.map((job) => {
      const active = ["running", "queued"].includes(job.status);
      const artifact = job.status === "completed" && ["backup", "upload"].includes(job.kind);
      const exported = job.status === "completed" && job.kind === "export";
      return <article key={job.id}>
        <div className="admin-maintenance-heading"><strong>{kinds[job.kind]} · {statuses[job.status]}</strong>
          <label><input aria-label={`选择 ${job.id}`} type="checkbox" checked={selected.includes(job.id)} disabled={active}
            onChange={(event) => setSelected(event.target.checked ? [...selected, job.id] : selected.filter((id) => id !== job.id))} />选择</label>
        </div>
        <p className="admin-maintenance-filename">{job.name}</p>
        <p>{dateFormat.format(job.created * 1000)} · {bytes(job.bytes)} · {job.files} 个文件 ·
          用时 {Math.max(0, Math.floor((job.finished || Date.now() / 1000) - job.created))} 秒
          {job.version ? ` · v${job.version}` : ""}{artifact ? " · 已加密" : ""}{exported ? " · 临时公开资源文件" : ""}{job.integrity === "verified" ? " · 校验通过" : ""}</p>
        <p>{job.step}</p>
        {job.groups.length > 0 && <p>{job.groups.map((group) => categories[group]).join("、")}</p>}
        {job.events.length > 0 && <details><summary>执行日志</summary><ol>{job.events.map((event, index) => <li key={index}>
          {dateFormat.format(event.time * 1000)} · {event.step}</li>)}</ol></details>}
        {job.manifest && <details><summary>备份信息与服务器环境</summary>
          <div className="admin-maintenance-grid">
            <div><h4>原服务器</h4><pre>{JSON.stringify(job.manifest, null, 2)}</pre></div>
            <div><h4>当前服务器</h4><pre>{JSON.stringify(state.target, null, 2)}</pre></div>
          </div>
        </details>}
        {job.report && <details><summary>恢复报告</summary><p>已恢复 {job.report.restored.map((group) => categories[group]).join("、")}</p>
          {!!job.report.skipped.length && <p>跳过 {job.report.skipped.map((group) => categories[group]).join("、")}</p>}
          {job.report.manual.map((line) => <p key={line}>{line}</p>)}</details>}
        <div className="admin-maintenance-actions">
          {active && <button disabled={busy} onClick={() => void action("/cancel", { id: job.id })}>取消任务</button>}
          {(artifact || exported) && !setup && <button disabled={busy} onClick={() => void execute(async () => {
            await post("/grant", { id: job.id });
            const link = document.createElement("a");
            link.href = `${prefix}/download/${job.id}`;
            link.download = job.name;
            link.click();
          })}>{exported ? "下载导出文件" : "下载备份"}</button>}
          {artifact && <button disabled={busy} onClick={() => void action("/verify", { id: job.id })}>校验</button>}
          {artifact && job.integrity === "verified" && job.groups.some((group) => live.includes(group)) &&
            <button disabled={busy} onClick={() => {
              setRestoreGroups(live.filter((group) => setup || job.groups.includes(group)));
              setRestore(job); setConfirm("");
            }}>恢复</button>}
        </div>
        {artifact && !setup && job.groups.includes("uploads") && <details><summary>导出公开资源</summary>
          <label>文件相对路径<input value={publicFile} onChange={(event) => setPublicFile(event.target.value)}
            placeholder="例如 1760000000-photo.png" /></label>
          <div className="admin-maintenance-actions">
            <button disabled={busy} onClick={() => void action("/export", { id: job.id })}>生成资源 ZIP</button>
            <button disabled={busy || !publicFile.trim()} onClick={() => void action("/export", {
              id: job.id, file: publicFile.trim(),
            })}>导出指定文件</button>
          </div>
        </details>}
      </article>;
    })}</div>}
  </section>;
}

export function SetupWizard({ onComplete, theme }: { onComplete: () => void; theme: string }) {
  const [setupToken, setSetupToken] = useState("");
  const [accepted, setAccepted] = useState("");
  const [mode, setMode] = useState<"new" | "restore">("new");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  return <main className="admin-shell admin-setup" data-admin-theme={theme}>
    <section className="admin-maintenance">
      <h1>初始化网站</h1>
      {!accepted ? <form onSubmit={async (event) => {
        event.preventDefault(); setBusy(true); setError("");
        try {
          await maintenanceRequest("/api/setup", "", setupToken, "/jobs");
          setAccepted(setupToken);
        } catch (reason) { setError((reason as Error).message); }
        finally { setBusy(false); }
      }}>
        <label>服务器初始化令牌<input type="password" value={setupToken} onChange={(event) => setSetupToken(event.target.value)} required /></label>
        <button disabled={busy}>验证服务器所有权</button>
      </form> : <>
        <div className="admin-maintenance-actions">
          <button aria-pressed={mode === "new"} onClick={() => setMode("new")}>全新初始化</button>
          <button aria-pressed={mode === "restore"} onClick={() => setMode("restore")}>从备份恢复</button>
        </div>
        {mode === "new" ? <form onSubmit={async (event) => {
          event.preventDefault(); setBusy(true); setError("");
          const form = new FormData(event.currentTarget);
          try {
            await maintenanceRequest("/api/setup", "", accepted, "/initialize", json(Object.fromEntries(form)));
            onComplete();
          } catch (reason) { setError((reason as Error).message); }
          finally { setBusy(false); }
        }}>
          <label>网站名称<input name="siteTitle" maxLength={120} /></label>
          <label>管理员邮箱<input type="email" name="username" autoComplete="username" required /></label>
          <label>管理员密码<input type="password" name="newPassword" minLength={12} maxLength={512} autoComplete="new-password" required /></label>
          <button disabled={busy}>创建网站并进入登录</button>
        </form> : <BackupPanel setupToken={accepted} onRestored={onComplete} />}
      </>}
      {error && <p role="alert">{error}</p>}
    </section>
  </main>;
}
