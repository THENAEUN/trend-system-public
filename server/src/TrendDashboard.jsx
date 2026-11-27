import { useEffect, useMemo, useState } from "react";
import "./trend-dashboard.css";

const INDUSTRIES = [
  { id: "cafe-dessert", label: "카페(음료·디저트)", icon: "☕" },
  { id: "restaurant", label: "요식업", icon: "♨" },
  { id: "accommodation", label: "숙박업", icon: "⌂" },
  { id: "experience", label: "체험·관광업", icon: "✧" },
  { id: "festival", label: "축제", icon: "⚑" },
];

const SIGNALS = {
  rising: { label: "상승", description: "최근 7일 7건 이상 · 여러 날짜 · 매장/후기 확산", tone: "green" },
  steady: { label: "유지", description: "최근 7일 3~6건 · 판매·언급이 이어짐", tone: "blue" },
  watch: { label: "관찰", description: "최근 7일 0~2건 또는 반복·확산 근거 부족", tone: "amber" },
};
const COLLECTION = {
  success: { label: "자료 검토 완료", message: "수집한 자료를 바탕으로 관심 키워드의 변화를 살폈습니다." },
  partial: { label: "일부 재검토 대기", message: "일부 항목의 최신 검토가 완료되지 않았습니다. 각 키워드의 상태 설명과 자료 날짜를 함께 확인해 주세요." },
  unavailable: { label: "최신 수집 불가", message: "최신 자료를 수집하지 못했습니다. 자료가 부족한 상태를 관심의 유지로 해석하지 않습니다." },
  not_run: { label: "최신 수집 대기", message: "최신 자료 수집 전입니다. 관심 키워드의 변화는 추가 관찰이 필요합니다." },
};
const DATE_SOURCES = {
  naver_postdate: "네이버 제공 게시일",
  naver_pubdate: "네이버 제공 기사 날짜",
  archived_published_at: "저장된 게시일",
  page_visible_publication_date: "페이지에 표시된 게시일",
  page_metadata: "페이지에 기록된 게시일",
  matched_attribution: "페이지 게시일과 대조",
};
const PROVENANCE_LABELS = {
  naver_search_archive: "기존 네이버 검색 자료",
  naver_prepared_archive: "기존 네이버 정리 자료",
  naver_search_live: "새 네이버 검색 자료",
};

function knownLabel(labels, key) {
  return typeof key === "string" && Object.hasOwn(labels, key) ? labels[key] : null;
}

function countLabel(value) {
  return Number.isInteger(value) && value >= 0 ? value.toLocaleString("ko-KR") : "—";
}

function verificationLabel(source) {
  if (source.verified !== true) return "추가 확인 필요";
  if (source.verification_scope === "collector_document") return "검색 요약·게시일 확인";
  if (source.verification_scope === "tool_source_and_page") return "원문·날짜 확인";
  return "내용·날짜 확인";
}

function dateLabel(value, withTime = false) {
  if (!value) return "기록 없음";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "기록 없음";
  return new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
    ...(withTime ? { hour: "2-digit", minute: "2-digit", hour12: false } : {}),
  }).format(date);
}

function safeUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

function evidenceFor(record) {
  const seen = new Set();
  return (Array.isArray(record.evidence) ? record.evidence : []).filter((source) => {
    if (!source || typeof source !== "object") return false;
    const url = safeUrl(source.url);
    if (!url || seen.has(url)) return false;
    seen.add(url);
    return true;
  });
}

function sourceName(source) {
  return typeof source.publisher === "string" && source.publisher.trim()
    ? source.publisher : new URL(source.url).hostname.replace(/^www\./, "");
}

function evidenceStats(record) {
  const sources = evidenceFor(record);
  const verified = sources.filter((source) => source.verified === true);
  const publisherCount = record.metrics?.independent_publisher_count;
  return {
    sources,
    verified: verified.length,
    publishers: Number.isInteger(publisherCount) && publisherCount >= 0 ? publisherCount : null,
    nonPromotional: verified.filter((source) => source.is_promotional === false).length,
  };
}

function cleanRecords(records) {
  return records.filter((record) => record && typeof record === "object" && typeof record.name === "string");
}

function signalStatus(record) {
  return Object.hasOwn(SIGNALS, record.signal_status) ? record.signal_status : "watch";
}

function informationCount(record, period = 30) {
  const basis = period === 7 ? record.signal_basis : record.information_basis;
  const count = basis?.kind === "rolling_information" ? basis.information_count : null;
  return Number.isInteger(count) && count >= 0 ? count : -1;
}

export default function TrendDashboard() {
  const [industry, setIndustry] = useState("cafe-dessert");
  const [filter, setFilter] = useState("all");
  const [sort, setSort] = useState("information");
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setData(null);
    async function load() {
      try {
        const response = await fetch(`/api/trend-market?industry=${encodeURIComponent(industry)}`, {
          signal: controller.signal, headers: { Accept: "application/json" },
        });
        if (!response.ok) throw new Error(`자료를 불러오지 못했습니다. (응답 ${response.status})`);
        const result = await response.json();
        if (result?.industry !== industry || !Array.isArray(result.items)) {
          throw new Error("분석 결과의 형식을 확인할 수 없습니다.");
        }
        if (!controller.signal.aborted) setData(result);
      } catch (requestError) {
        if (!controller.signal.aborted) {
          setError(requestError instanceof SyntaxError
            ? "분석 결과를 읽지 못했습니다. 잠시 후 다시 시도해 주세요."
            : requestError.message || "자료를 불러오지 못했습니다.");
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    load();
    return () => controller.abort();
  }, [industry, refresh]);

  // A changed industry must never briefly display the preceding industry's data.
  const current = data?.industry === industry ? data : null;
  const keywords = useMemo(() => cleanRecords(current?.items || []), [current]);
  const signalCounts = useMemo(() => Object.fromEntries(Object.keys(SIGNALS).map((status) => {
    const count = current?.summary?.signal_counts?.[status];
    return [status, Number.isInteger(count) && count >= 0 ? count : keywords.filter((record) => signalStatus(record) === status).length];
  })), [current, keywords]);
  const items = useMemo(() => keywords.filter((record) => filter === "all" || signalStatus(record) === filter).sort((a, b) => {
    if (sort === "information") return informationCount(b) - informationCount(a) || a.name.localeCompare(b.name, "ko");
    if (sort === "signal-information") return informationCount(b, 7) - informationCount(a, 7) || a.name.localeCompare(b.name, "ko");
    if (sort === "name") return a.name.localeCompare(b.name, "ko");
    const timestamp = (record) => Date.parse(record.signal_basis?.window_end || record.last_evaluated || record.last_seen || "") || 0;
    return timestamp(b) - timestamp(a);
  }), [filter, keywords, sort]);
  const selectedIndustry = INDUSTRIES.find((item) => item.id === industry);
  const collection = COLLECTION[current?.collection_status] || COLLECTION.unavailable;
  const quality = current?.quality && typeof current.quality === "object" ? current.quality : null;
  const incomplete = quality?.status === "insufficient";
  const awaiting = loading || !current;

  return (
    <div className="trend-app">
      <a className="skip-link" href="#market-results">분석 결과로 이동</a>
      <header className="topbar">
        <div className="topbar-inner">
          <a href="#" className="brand" aria-label="전주 관광 트렌드 홈">
            <span className="brand-mark" aria-hidden="true">↗</span>
            <div><strong>전주 관광 트렌드</strong><span>사업의 다음 아이디어를 발견하는 곳</span></div>
          </a>
          <span className="schedule-chip"><span aria-hidden="true">◷</span> 집계 기준 {dateLabel(current?.signal_analysis_date || current?.summary?.signal_window_end)} <small>KST</small></span>
        </div>
      </header>

      <main className="dashboard-shell">
        <section className="hero">
          <div className="hero-copy">
            <p className="eyebrow">TOURISM TREND OBSERVATORY</p>
            <h1>지금의 흐름에서,<br /><em>다음 기회</em>를 발견하세요.</h1>
            <p className="hero-description">5개 업종의 최근 30일 근거자료를 모아 보여줍니다.<br className="desktop-break" /> 상승·유지·관찰은 최근 7일의 독립 정보로 판정합니다.</p>
          </div>
          <aside className="scope-card">
            <span className="scope-icon" aria-hidden="true">◎</span>
            <p className="eyebrow">분석 범위</p>
            <strong>전국의 흐름,<br />전주를 위한 아이디어</strong>
            <p>대한민국 시장의 공개 자료를 분석합니다.<br />전주 지역의 유행 여부는 별도 확인이 필요합니다.</p>
          </aside>
        </section>

        <nav className="industry-nav" aria-label="분석 업종 선택">
          {INDUSTRIES.map((item) => (
            <button key={item.id} type="button" aria-pressed={industry === item.id}
              className={`industry-button${industry === item.id ? " selected" : ""}`}
              onClick={() => { setIndustry(item.id); setFilter("all"); }}>
              <span aria-hidden="true">{item.icon}</span>{item.label}
            </button>
          ))}
        </nav>

        <section id="market-results" className="market-results" aria-busy={loading}>
          <div className="market-heading">
            <div><p className="eyebrow">MARKET BRIEF</p><h2>{selectedIndustry.label} 관심 키워드</h2></div>
            <div className="update-info">
              <span>자료 표시 · 최근 30일 <b>{dateLabel(current?.summary?.information_window_start)} ~ {dateLabel(current?.summary?.information_window_end)}</b></span>
              <span>상태 판정 · 최근 7일 <b>{dateLabel(current?.summary?.signal_window_start)} ~ {dateLabel(current?.summary?.signal_window_end)}</b></span>
              <span>집계 갱신 {dateLabel(current?.signals_evaluated_at, true)}</span>
              <span>기존 자료 검토 기준 {dateLabel(current?.analysis_date)}</span>
            </div>
          </div>

          {loading ? (
            <div className="notice loading-notice" role="status"><span className="spinner" aria-hidden="true" />업종별 분석 결과를 불러오고 있습니다.</div>
          ) : error ? (
            <div className="notice error-notice" role="alert"><div><strong>분석 결과를 불러오지 못했습니다</strong><p>{error}</p></div><button type="button" onClick={() => setRefresh((value) => value + 1)}>다시 시도</button></div>
          ) : current ? (
            <div className={`notice collection-notice ${incomplete || current.stale || current.collection_status !== "success" ? "attention" : ""}`} role="status">
              <span className="notice-dot" aria-hidden="true" />
              <div><strong>자료 수집·추가 검수 현황 · {collection.label}{current.stale ? " · 이전 수집 기록" : ""}</strong><p>{collection.message}{incomplete ? " 추가 검수가 필요한 내용은 아래 현황에 표시합니다." : ""}{current.stale ? " 기존 수집·검토 기록이 최신 기준일보다 이전입니다." : ""} 저장 자료에서 최근 30일 근거와 최근 7일 판정 자료를 각각 집계합니다.</p></div>
              <button className="refresh-button" type="button" onClick={() => setRefresh((value) => value + 1)}>결과 새로고침</button>
            </div>
          ) : null}

          {!loading && !error && current ? <ResearchCoverage quality={quality} mode={current.research_mode} analysisDate={current.analysis_date} /> : null}

          <div className="summary-grid">
            {Object.entries(SIGNALS).map(([status, signal]) => <SummaryCard key={status} label={signal.label} count={awaiting ? "—" : signalCounts[status]} detail={signal.description} tone={signal.tone} />)}
          </div>

          <div className="results-toolbar">
            <div className="section-switcher" role="group" aria-label="관심 키워드 상태 필터">
              <button type="button" aria-pressed={filter === "all"} className={filter === "all" ? "active" : ""} onClick={() => setFilter("all")}>전체 <span>{awaiting ? "—" : keywords.length}</span></button>
              {Object.entries(SIGNALS).map(([status, signal]) => <button key={status} type="button" aria-pressed={filter === status} className={filter === status ? "active" : ""} onClick={() => setFilter(status)}>{signal.label} <span>{awaiting ? "—" : signalCounts[status]}</span></button>)}
            </div>
            <label className="sort-label">정렬<select value={sort} onChange={(event) => setSort(event.target.value)}><option value="information">최근 30일 정보순</option><option value="signal-information">최근 7일 정보순</option><option value="recent">최근 집계순</option><option value="name">이름순</option></select></label>
          </div>
          <p className="section-description" id="signal-description">누적 정보·작성자·매체와 근거자료는 최근 30일 기준으로 표시합니다. 상태는 최근 7일의 독립 정보만 사용해 7건 이상이면 상승, 3~6건이면 유지, 0~2건이면 관찰로 살핍니다. 상승은 여러 날짜에 걸쳐 등장하고, 여러 브랜드·매장이나 독립적인 소비자 후기로 확산이 확인되어야 합니다. 7건 이상이어도 하루에 몰리거나 확산 근거가 부족하면 관찰합니다. 한 브랜드의 발표만 주로 확인되는 경우도 관찰합니다. 두 기간 모두 같은 보도자료를 복제한 기사는 1건으로 셉니다.</p>

          {!loading && !error && current && (items.length ? (
            <div className="trend-grid" aria-describedby="signal-description">{items.map((record, index) => <KeywordCard key={`${industry}-${record.id || record.name}-${index}`} record={record} />)}</div>
          ) : (
            <div className="empty-state">
              <div className="empty-symbol" aria-hidden="true">⌁</div>
              <h3>{filter !== "all" ? `현재 ‘${SIGNALS[filter].label}’ 상태의 키워드가 없습니다` : "현재 표시할 관심 키워드가 없습니다"}</h3>
              <p>{filter !== "all" ? "최근 7일의 독립 정보 수와 등장 날짜·출처를 기준으로 상태를 표시합니다. 다른 상태의 키워드도 함께 살펴보세요." : incomplete ? "자료 수집과 검토가 더 필요합니다. 이 결과는 시장에 관심 키워드가 없다는 의미가 아닙니다." : "자료를 수집하고 관심 키워드를 정리한 뒤 이곳에 표시합니다."}</p>
              {filter !== "all" && keywords.length > 0 ? <button type="button" onClick={() => setFilter("all")}>전체 키워드 {keywords.length}개 보기 <span aria-hidden="true">→</span></button> : null}
            </div>
          ))}
        </section>

        <section className="method-note">
          <div><p className="eyebrow">HOW WE READ THE SIGNALS</p><h2>한 번의 화제보다,<br />이어지는 변화를 봅니다.</h2></div>
          <ol><li><span>01</span><div><strong>새 정보를 하루에 한 번 추가</strong><p>관련 기사와 게시물을 누적하고, 같은 보도자료의 복제 기사는 1건으로 묶습니다.</p></div></li><li><span>02</span><div><strong>최근 30일 근거를 함께 확인</strong><p>게시일 기준 최근 30일의 독립 정보와 작성자·매체, 근거자료 전체를 표시합니다. 기간 밖의 원본 기록도 보관합니다.</p></div></li><li><span>03</span><div><strong>상태는 최근 7일만으로 갱신</strong><p>최근 7일의 7건·3건을 기준으로 날짜와 출처 분포를 함께 살핍니다. 30일 누적량이 많아도 최근 7일이 0건이면 관찰을 이어갑니다.</p></div></li></ol>
        </section>
        <footer className="dashboard-footer"><span>전주 관광 트렌드</span><p>공개 자료 기반 시장 관찰 · 모든 날짜와 시간은 한국 표준시(KST)</p></footer>
      </main>
    </div>
  );
}

function ResearchCoverage({ quality, mode, analysisDate }) {
  const reasons = Array.isArray(quality?.reasons) ? quality.reasons.filter((reason) => typeof reason === "string" && reason.trim()) : [];
  const measures = [
    { label: "보관 중인 자료", value: countLabel(quality?.document_count), unit: "건", detail: "날짜별로 누적한 게시물·기사" },
    { label: "최근 30일 자료", value: countLabel(quality?.recent_document_count), unit: "건", detail: "게시일을 확인한 최신 자료" },
    { label: "검토한 항목", value: `${countLabel(quality?.reviewed_count)} / ${countLabel(quality?.tracked_count)}`, unit: "개", detail: "이번 검토 / 추적 중인 항목" },
    { label: "작성자·매체", value: countLabel(quality?.independent_source_count), unit: "곳", detail: "블로그 계정·매체별로 구분" },
  ];
  return (
    <section className="research-coverage" aria-label="자료 수집·추가 검수 현황">
      <div className="coverage-heading"><h3>자료 수집·추가 검수 현황</h3><span>{mode === "bootstrap" ? "초기 자료 구성" : mode === "daily" ? "일일 자료 갱신" : "자료 현황"}</span></div>
      <dl className="coverage-metrics">{measures.map((measure) => <div key={measure.label}><dt>{measure.label}</dt><dd>{measure.value}<small>{measure.unit}</small><p>{measure.detail}</p></dd></div>)}</dl>
      <p className="coverage-caption">위 수치는 {dateLabel(analysisDate)} 수집·검토 기록 기준의 업종 전체 현황입니다. 아래 카드의 키워드별 최근 30일 집계와는 범위가 다르며, 상태는 최근 7일의 독립 정보만으로 계산합니다.</p>
      {quality ? <p className="coverage-caption">이번에 수집한 자료 {countLabel(quality.fresh_document_count)}건 · 검색 완료 {countLabel(quality.successful_queries)} / {countLabel(quality.query_count)}회 · 내용·날짜 확인 근거 {countLabel(quality.verified_evidence_count)}건</p> : <p className="coverage-caption">이전 결과에는 조사 범위 기록이 없습니다. 다음 조사에서 수집 범위와 검토 현황을 기록합니다.</p>}
      {quality?.status === "insufficient" ? <div className="coverage-gaps"><strong>수집·추가 검수에서 남은 사항</strong>{reasons.length ? <ul>{reasons.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul> : <p>최신 자료 수집과 항목별 근거 검증을 더 진행해야 합니다.</p>}<p>최근 7일 집계는 아래 기준으로 별도 계산합니다.</p></div> : null}
    </section>
  );
}

function SummaryCard({ label, count, detail, tone = "neutral" }) {
  return <div className={`summary-card ${tone}`}><span>{label}</span><strong>{count}<small>{count !== "—" ? "개" : ""}</small></strong><p>{detail}</p></div>;
}

function CountedSourceList({ sources, period }) {
  const ordered = [...sources].sort((left, right) => {
    const timestamp = (source) => Date.parse(source.published_at || "") || 0;
    return timestamp(right) - timestamp(left) || left.url.localeCompare(right.url);
  });
  return <ul className="sources-list rolling-sources-list" tabIndex={0} aria-label={`최근 ${period}일 독립 정보 출처, 최신순`}>{ordered.map((source) => (
    <li key={source.url}>
      <div className="source-meta"><span>{sourceName(source)}</span><time dateTime={source.published_at}>{dateLabel(source.published_at)}</time></div>
      <a href={safeUrl(source.url)} target="_blank" rel="noopener noreferrer">{source.title || "출처 열기"}<span aria-hidden="true"> ↗</span></a>
      {source.excerpt ? <p>{source.excerpt}</p> : null}
      {period === 30 && source.used_for_signal === true ? <div className="source-tags"><span className="signal-source-tag">상태 판정에 사용</span></div> : null}
    </li>
  ))}</ul>;
}

function InformationBasis({ basis }) {
  if (!basis || typeof basis !== "object" || basis.kind !== "rolling_information") {
    return <div className="signal-basis information-basis"><div className="signal-basis-heading"><strong>최근 30일 근거자료</strong></div><p>최근 30일 자료의 집계를 기다리고 있습니다.</p></div>;
  }
  const sources = evidenceFor({ evidence: basis.sources });
  return (
    <div className="signal-basis information-basis">
      <div className="signal-basis-heading"><strong>최근 30일 근거자료</strong><span>{dateLabel(basis.window_start)} ~ {dateLabel(basis.window_end)}</span></div>
      <dl className="rolling-metrics">
        <div><dt>누적 독립 정보</dt><dd>{countLabel(basis.information_count)}<small>건</small></dd></div>
        <div><dt>등장 날짜</dt><dd>{countLabel(basis.appearance_days)}<small>일</small></dd></div>
        <div><dt>작성자·매체</dt><dd>{countLabel(basis.source_count)}<small>곳</small></dd></div>
      </dl>
      <p className="signal-basis-caption">게시일 기준 최근 30일 자료입니다. 같은 보도자료의 복제 기사는 1건으로 계산합니다.{Number.isInteger(basis.duplicate_count) && basis.duplicate_count > 0 ? ` 중복 ${countLabel(basis.duplicate_count)}건을 제외했습니다.` : ""} 상태 판정에는 아래 최근 7일 자료만 사용합니다.</p>
      <details className="card-details counted-sources"><summary>최근 30일 근거자료 전체 <span>{countLabel(basis.information_count)}건 · 최신순</span></summary>
        {sources.length ? <><p className="historical-caption">상태 판정에 사용한 출처에는 표시를 붙였습니다. 기간별로 중복을 묶어 대표 출처가 다를 수 있으며, 최근 7일 판정 출처는 아래에서 모두 확인할 수 있습니다.</p><CountedSourceList sources={sources} period={30} /></> : <p className="details-empty">{basis.information_count === 0 ? "최근 30일에 확인된 독립 정보가 없습니다." : "집계에 포함된 출처 링크를 확인할 수 없습니다."}</p>}
        {basis.sources_truncated === true || sources.length < basis.information_count ? <p className="details-empty">독립 정보 {countLabel(basis.information_count)}건 중 열 수 있는 출처 링크 {sources.length}건을 표시합니다.</p> : null}
      </details>
    </div>
  );
}

function SignalBasis({ basis }) {
  if (!basis || typeof basis !== "object" || basis.kind !== "rolling_information") {
    return <div className="signal-basis classification-basis"><div className="signal-basis-heading"><strong>상태 판정 · 최근 7일</strong></div><p>최근 7일 자료의 집계를 기다리고 있습니다.</p></div>;
  }
  const sources = evidenceFor({ evidence: basis.sources });
  const dailyCounts = (Array.isArray(basis.daily_counts) ? basis.daily_counts : [])
    .filter((day) => day && /^\d{4}-\d{2}-\d{2}$/.test(day.date) && Number.isInteger(day.count) && day.count >= 0)
    .sort((left, right) => left.date.localeCompare(right.date));
  const maximum = Math.max(1, ...dailyCounts.map((day) => day.count));
  return (
    <div className="signal-basis classification-basis">
      <div className="signal-basis-heading"><strong>상태 판정 · 최근 7일</strong><span>{dateLabel(basis.window_start)} ~ {dateLabel(basis.window_end)}</span></div>
      <dl className="rolling-metrics">
        <div><dt>독립 정보</dt><dd>{countLabel(basis.information_count)}<small>건</small></dd></div>
        <div><dt>등장 날짜</dt><dd>{countLabel(basis.appearance_days)}<small>일</small></dd></div>
        <div><dt>작성자·매체</dt><dd>{countLabel(basis.source_count)}<small>곳</small></dd></div>
      </dl>
      {dailyCounts.length ? <ol className="daily-information" aria-label="최근 7일 날짜별 독립 정보 수">{dailyCounts.map((day) => (
        <li key={day.date} aria-label={`${dateLabel(day.date)} ${day.count}건`}>
          <span className="daily-count" aria-hidden="true">{countLabel(day.count)}</span>
          <span className="daily-bar-track" aria-hidden="true"><span className="daily-bar" style={{ height: `${day.count / maximum * 100}%` }} /></span>
          <time dateTime={day.date} aria-hidden="true">{day.date.slice(5).replace("-", "/")}</time>
        </li>
      ))}</ol> : <p>날짜별 집계 자료가 없습니다.</p>}
      <p>소비자 후기 {countLabel(basis.consumer_review_count)}건{Number.isInteger(basis.business_count) && basis.business_count >= 0 ? ` · 확인된 브랜드·매장 ${countLabel(basis.business_count)}곳` : ""}</p>
      {typeof basis.distribution_reason === "string" && basis.distribution_reason.trim() ? <p>{basis.distribution_reason}</p> : null}
      <p className="signal-basis-caption">같은 보도자료의 복제 기사는 1건으로 계산합니다.{Number.isInteger(basis.duplicate_count) && basis.duplicate_count > 0 ? ` 중복 ${countLabel(basis.duplicate_count)}건을 제외했습니다.` : ""} 7일 범위 밖의 자료는 위 건수에 포함하지 않습니다.</p>
      <details className="card-details counted-sources"><summary>최근 7일 상태 판정에 사용한 출처 <span>{countLabel(basis.information_count)}건</span></summary>
        {sources.length ? <CountedSourceList sources={sources} period={7} /> : <p className="details-empty">{basis.information_count === 0 ? "최근 7일에 계산할 독립 정보가 없습니다. 키워드는 관찰 상태로 남겨 둡니다." : "계산에 포함된 출처 링크를 확인할 수 없습니다."}</p>}
        {basis.sources_truncated === true || sources.length < basis.information_count ? <p className="details-empty">계산된 정보 중 링크 {sources.length}건을 표시합니다.</p> : null}
      </details>
    </div>
  );
}

function KeywordCard({ record }) {
  const stats = evidenceStats(record);
  const history = Array.isArray(record.signal_history) ? record.signal_history.filter((event) => event && typeof event === "object" && Object.hasOwn(SIGNALS, event.signal_status)) : [];
  const status = signalStatus(record);
  const label = typeof record.signal_label === "string" && record.signal_label.trim() ? record.signal_label : SIGNALS[status].label;
  return (
    <article className="trend-card">
      <div className="card-header"><span className={`signal-badge ${status}`}>{label}</span><span className="evaluated-date">집계 기준 {dateLabel(record.signal_basis?.window_end)}</span></div>
      <h3>{record.name}</h3>
      <p className="trend-description">{typeof record.summary === "string" && record.summary ? record.summary : "요약 정보가 아직 등록되지 않았습니다."}</p>
      <InformationBasis basis={record.information_basis} />
      <div className="reason-box"><strong>{label}으로 표시한 이유 · 최근 7일 기준</strong><p>{typeof record.signal_reason === "string" && record.signal_reason ? record.signal_reason : "최근 7일의 독립 정보 수와 날짜·출처를 확인하고 있습니다."}</p></div>
      <SignalBasis basis={record.signal_basis} />
      <div className="observation-period"><span>첫 관찰 {dateLabel(record.first_seen)}</span><span>최근 관찰 {dateLabel(record.last_seen)}</span></div>
      <details className="card-details"><summary>이전 검토 자료 <span>{stats.sources.length}건</span></summary>
        <p className="historical-caption">키워드의 배경을 살핀 자료입니다. 최근 30일 근거자료와 최근 7일 판정 집계와는 별도로 보관하며, 해당 기간 밖의 자료가 포함될 수 있습니다.</p>
        {record.review_provenance?.kind === "workspace_review" ? <p className="historical-caption">저장 자료 추가 검수 반영</p> : null}
        <p className="historical-caption">내용·날짜 확인 {stats.verified}건 · 비홍보 확인 {stats.nonPromotional}건. 검색 요약 확인과 원문 확인의 범위는 각 출처에 표시합니다.</p>
        {stats.sources.length ? <ul className="sources-list">{stats.sources.map((source) => (
          <li key={source.url}><div className="source-meta"><span>{sourceName(source)}</span><time>{dateLabel(source.published_at)}</time></div><a href={safeUrl(source.url)} target="_blank" rel="noopener noreferrer">{source.title || "출처 열기"}<span aria-hidden="true"> ↗</span></a>{source.excerpt ? <p>{source.excerpt}</p> : null}<div className="source-tags"><span>{verificationLabel(source)}</span><span>{source.is_promotional === true ? "홍보성 자료" : source.is_promotional === false ? "비홍보 자료" : "홍보 여부 미확인"}</span>{knownLabel(DATE_SOURCES, source.publication_date_source || source.date_source) ? <span>{knownLabel(DATE_SOURCES, source.publication_date_source || source.date_source)}</span> : null}{knownLabel(PROVENANCE_LABELS, source.provenance) ? <span>{knownLabel(PROVENANCE_LABELS, source.provenance)}</span> : null}</div></li>
        ))}</ul> : <p className="details-empty">확인할 수 있는 출처 링크가 없습니다.</p>}
      </details>
      {history.length ? <details className="card-details"><summary>관심 신호 변화 <span>{history.length}회</span></summary>
        <ol className="history-list">{[...history].reverse().map((event, index) => <li key={`${event.date || event.evaluated_at || "event"}-${index}`}><div><time>{dateLabel(event.date || event.analysis_date || event.evaluated_at)}</time><strong>{SIGNALS[event.signal_status].label}</strong></div>{typeof event.signal_reason === "string" ? <p>{event.signal_reason}</p> : null}</li>)}</ol>
      </details> : null}
    </article>
  );
}
