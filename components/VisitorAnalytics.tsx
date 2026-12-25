"use client";

import { useEffect, useState } from "react";

type Day = { day: string; visitors: number; views: number };
type Rank = { name: string; total: number };
type Visit = { seen: number; country: string; city: string; device: string; os: string; browser: string; page: string; source: string };
type Summary = {
  today: Day; yesterday: Day; lifetime: number; online: number; trend: Day[];
  countries: Rank[]; cities: Rank[]; devices: Rank[]; recent: Visit[]; geo_configured: boolean;
};

const time = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});

function TrafficRanking({ title, entries }: { title: string; entries: Rank[] }) {
  return <section><h3>{title}</h3>{entries.length ? <ol className="admin-traffic-ranking">
    {entries.map(({ name, total }) => <li key={name}><span>{name}</span><strong>{total.toLocaleString()}</strong></li>)}
  </ol> : <p>暂无记录</p>}</section>;
}

export default function VisitorAnalytics({ token }: { token: string }) {
  const [days, setDays] = useState(7);
  const [data, setData] = useState<Summary | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let current = true;
    const load = async () => {
      try {
        const response = await fetch(`/api/admin/analytics?days=${days}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!response.ok) throw new Error("访客统计暂时不可用");
        const summary: Summary = await response.json();
        if (current) { setData(summary); setError(""); }
      } catch {
        if (current) setError("访客统计暂时不可用");
      }
    };
    setData(null);
    void load();
    const timer = window.setInterval(load, 30_000);
    return () => { current = false; window.clearInterval(timer); };
  }, [token, days]);
  const maximum = Math.max(1, ...(data?.trend.map((day) => Math.max(day.views, day.visitors)) || []));
  const points = (metric: "views" | "visitors") => data?.trend.map((day, index, trend) =>
    `${index * 600 / (trend.length - 1)},${106 - day[metric] * 98 / maximum}`).join(" ");
  return <section className="admin-maintenance" aria-label="访客统计">
    <header className="admin-maintenance-heading"><div><h2>访客统计</h2><p>北京时间 · 当前在线按最近 5 分钟估算</p></div>
      <label>统计范围 <select value={days} onChange={(event) => setDays(Number(event.target.value))}>
        {[7, 30, 90].map((value) => <option key={value} value={value}>近 {value} 天</option>)}
      </select></label>
    </header>
    {error && <p role="alert">{error}</p>}
    {!data && !error && <p role="status">正在读取访客统计…</p>}
    {data && <>
      <div className="admin-traffic-metrics">
        {[
          ["今日访问人数", data.today.visitors], ["今日访问次数", data.today.views],
          ["昨日访问人数", data.yesterday.visitors], ["累计访问人数（估算）", data.lifetime], ["当前在线人数", data.online],
        ].map(([label, value]) => <div key={label}><span>{label}</span><strong>{value.toLocaleString()}</strong></div>)}
      </div>
      {!data.geo_configured && <p>尚未配置本地城市数据库，网络所在地显示为未知。</p>}
      <h3>访问趋势</h3>
      <p>实线为访问次数，虚线为访问人数。峰值刻度 {maximum.toLocaleString()}。</p>
      <svg className="admin-traffic-chart" viewBox="-2 0 604 110" role="img" aria-label={`近 ${days} 天访问次数与人数趋势`}>
        <path d="M0 106 H600 M0 57 H600 M0 8 H600" stroke="currentColor" opacity=".12" />
        <polyline points={points("views")} stroke="currentColor" strokeWidth="2" fill="none" />
        <polyline points={points("visitors")} stroke="currentColor" strokeWidth="2" strokeDasharray="5 4" fill="none" />
      </svg>
      <div className="admin-traffic-dates"><time>{data.trend[0].day}</time><time>{data.today.day}</time></div>
      <details><summary>逐日数据</summary><div className="admin-maintenance-scroll"><table>
        <thead><tr><th>日期</th><th>人数</th><th>次数</th></tr></thead>
        <tbody>{[...data.trend].reverse().map((day) => <tr key={day.day}><td>{day.day}</td>
          <td>{day.visitors}</td><td>{day.views}</td></tr>)}</tbody>
      </table></div></details>
      <div className="admin-traffic-ranks">
        <TrafficRanking title="国家及地区" entries={data.countries} />
        <TrafficRanking title="城市" entries={data.cities} />
        <TrafficRanking title="设备类型" entries={data.devices} />
      </div>
      <h3>最近访问记录</h3>
      {!data.recent.length ? <p>暂无访问记录</p> : <div className="admin-maintenance-scroll" tabIndex={0}>
        <table><thead><tr>{["时间", "网络所在地", "设备", "操作系统", "浏览器", "页面", "来源"].map((label) => <th key={label}>{label}</th>)}</tr></thead>
          <tbody>{data.recent.map((visit, index) => <tr key={`${visit.seen}-${index}`}>
            <td>{time.format(visit.seen * 1000)}</td><td>{visit.country}－{visit.city}</td>
            <td>{visit.device}</td><td>{visit.os}</td><td>{visit.browser}</td><td>{visit.page}</td><td>{visit.source}</td>
          </tr>)}</tbody></table>
      </div>}
    </>}
  </section>;
}
