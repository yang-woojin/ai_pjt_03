"use strict";

import { readEventStream } from "./stream.mjs";

const PAGE_SIZE = 20;
const state = {
  sessionId: readSession(),
  busy: false,
  mutating: false,
  planLoading: false,
  planLoadVersion: 0,
  offset: 0,
  plans: [],
  total: 0,
  selectedPlan: null,
  deletingPlan: null,
  planNotice: null,
};

function readSession() {
  try {
    return localStorage.getItem("moviePlanner.sessionId");
  } catch {
    return null;
  }
}

function storeSession(sessionId) {
  state.sessionId = sessionId;
  try {
    if (sessionId) {
      localStorage.setItem("moviePlanner.sessionId", sessionId);
    } else {
      localStorage.removeItem("moviePlanner.sessionId");
    }
  } catch {
    // 저장 기능이 제한된 브라우저에서도 현재 탭의 대화를 계속한다.
  }
}

function element(id) {
  return document.getElementById(id);
}

function createElement(tag, className = "", text = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function createButton(text, className, onClick) {
  const button = createElement("button", className, text);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

const errorMessages = {
  LLM_RATE_LIMITED: "영화 추천 사용량 한도에 도달했어요. 한도를 확인한 뒤 다시 요청해 주세요.",
  LLM_CONFIG_ERROR: "추천에 필요한 API 키·모델 설정을 확인해 주세요.",
  INVALID_KEY: "API 키와 호출 권한을 확인해 주세요.",
  LLM_ERROR: "추천 서비스가 응답하지 않았어요. 잠시 후 다시 요청해 주세요.",
  MEMORY_CONFLICT: "같은 대화의 다른 요청이 먼저 처리됐어요. 다시 보내 주세요.",
  MEMORY_UNAVAILABLE: "이전 대화를 불러오지 못했어요. 잠시 후 다시 시도해 주세요.",
};

function requestError(data) {
  const detail = data?.detail;
  let message = "요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요.";
  if (Array.isArray(detail)) message = "입력한 날짜와 시각 등 필수 항목을 확인해 주세요.";
  else if (typeof detail === "string") message = detail;
  else if (detail?.code) message = errorMessages[detail.code] || detail.message || message;
  const error = new Error(message);
  error.sessionId = detail?.session_id;
  return error;
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      ...options,
      headers: { Accept: "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}) },
    });
  } catch {
    throw new Error("서버에 연결하지 못했어요. 연결 상태를 확인하고 다시 시도해 주세요.");
  }
  if (response.status === 204) return null;
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("응답을 읽지 못했어요. 잠시 후 다시 시도해 주세요.");
  }
  if (!response.ok) {
    throw requestError(data);
  }
  return data;
}

async function streamChat(message, onProgress) {
  let response;
  try {
    response = await fetch("/api/chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ message, session_id: state.sessionId }),
    });
  } catch {
    throw new Error("서버에 연결하지 못했어요. 연결 상태를 확인하고 다시 시도해 주세요.");
  }
  if (!response.ok) throw requestError(await response.json());
  let result = null;
  await readEventStream(response, (type, data) => {
    if (type === "session") storeSession(data.session_id);
    else if (type === "progress") onProgress(data);
    else if (type === "result") result = data;
    else if (type === "error") throw requestError(data);
  });
  if (!result) throw new Error("실행 연결이 종료됐어요. 답변을 확인하려면 다시 요청해 주세요.");
  return result;
}

const stageLabels = {
  analyze: "요청 분석", plan: "작업 계획 수립", execute: "Tool 실행", judge: "제약 적합성 판단", respond: "최종 응답 정리",
};
const toolLabels = {
  get_box_office: "영화 후보 조회", get_movie_details: "영화 상세 조회", search_theaters: "영화관 검색",
};
const toolErrors = {
  INVALID_KEY: "API 키 누락 또는 인증 실패예요. 키 설정과 호출 권한을 확인해 주세요.",
  BAD_ARGUMENT: "조회 조건을 확인해 주세요.", NO_DATA: "조회 결과가 없어요.",
  NOT_FOUND: "해당 대상을 찾지 못했어요.", NO_RUNTIME: "러닝타임을 확인하지 못했어요.",
  UPSTREAM_ERROR: "외부 서비스 조회에 실패했어요.",
};

function executionPanel() {
  const details = createElement("details", "execution-panel");
  details.open = true;
  details.setAttribute("aria-live", "off");
  const summary = createElement("summary", "", "실행 과정 · 진행 중");
  const list = createElement("ol", "execution-list");
  details.append(summary, list);
  const stages = new Map();
  const calls = new Map();
  const pending = new Set();
  let lastSequence = 0;
  let hadFailure = false;

  function row(title, note = "", status = "진행 중", className = "running") {
    const item = createElement("li", `execution-item ${className}`);
    const heading = createElement("div", "execution-heading");
    const badge = createElement("span", "execution-status", status);
    const description = createElement("p", "execution-note", note);
    heading.append(createElement("span", "", title), badge);
    item.append(heading, description);
    list.append(item);
    const record = { item, badge, description };
    if (className === "running") pending.add(record);
    return record;
  }

  function finishRow(record, failed, note, reused = false) {
    if (!record) return;
    hadFailure = hadFailure || failed;
    record.item.className = `execution-item ${failed ? "failed" : "completed"}`;
    record.badge.textContent = failed ? "실패" : reused ? "재사용" : "완료";
    record.description.textContent = note;
    pending.delete(record);
  }

  function toolNote(payload) {
    const values = payload.arguments || {};
    const labels = { target_date: "기준일", movie_code: "영화 코드", region: "지역" };
    return Object.entries(values).map(([key, value]) => `${labels[key] || key} ${value ?? "기본값"}`).join(" · ");
  }

  function update(event) {
    if (event.sequence <= lastSequence) return;
    lastSequence = event.sequence;
    const payload = event.payload;
    if (event.type === "stage_started") {
      const label = stageLabels[event.stage] || event.stage;
      stages.set(event.stage, row(label));
      summary.textContent = `실행 과정 · ${label}`;
      element("progress-label").textContent = `${label} 중이에요.`;
    } else if (event.type === "stage_finished") {
      const note = `${(payload.elapsed_ms / 1000).toFixed(2)}초`;
      finishRow(stages.get(event.stage), payload.status === "failed", note);
    } else if (event.type === "tool_requested") {
      calls.set(payload.call_id, row(toolLabels[payload.tool] || payload.tool, toolNote(payload)));
    } else if (event.type === "tool_responded" || event.type === "tool_reused") {
      const reused = event.type === "tool_reused";
      const record = reused ? row(toolLabels[payload.tool] || payload.tool, "", "재사용", "completed") : calls.get(payload.call_id);
      const failed = !payload.response.ok;
      const reason = failed ? toolErrors[payload.response.error.code] || "조회에 실패했어요." : reused ? "이미 확보한 결과를 다시 사용했어요." : "조회 결과를 받았어요.";
      finishRow(record, failed, `${toolNote(payload)} · ${reason} · ${(payload.elapsed_ms / 1000).toFixed(2)}초`, reused);
    } else if (event.type === "replan_requested") {
      row(`재계획 ${payload.next_replan_count}회`, payload.reason, "대안 탐색", "replanning");
      element("progress-label").textContent = "조건에 맞는 대안 후보를 찾고 있어요.";
    } else if (event.type === "llm_decision") {
      const intents = { plan: "관람 계획", fact: "정보 조회", other: "일반 대화" };
      row(`의도 판단 · ${intents[payload.intent] || payload.intent}`, payload.reason, "판단", "completed");
    } else if (event.type === "task_skipped") {
      row(toolLabels[payload.tool] || payload.tool, payload.reason, "건너뜀", "skipped");
    }
  }

  function finish(failed = false) {
    summary.textContent = failed ? "실행 과정 · 오류 발생" : hadFailure ? "실행 과정 · 일부 조회 실패" : "실행 과정 · 처리 완료";
    details.open = failed || hadFailure;
    for (const record of pending) {
      record.item.className = "execution-item skipped";
      record.badge.textContent = "기록 미완료";
      record.description.textContent = "완료 상태를 수신하지 못했어요.";
    }
    pending.clear();
    if (!list.children.length) list.append(createElement("li", "execution-note", "실행 기록을 받기 전에 연결이 종료됐어요."));
  }
  return { node: details, update, finish };
}

function formatDate(value) {
  return value ? value.slice(0, 10).replaceAll("-", ".") : "날짜 확인 필요";
}

function formatClock(value) {
  if (!value) return "시각 확인 필요";
  return value.includes("T") ? value.split("T")[1].slice(0, 5) : value.slice(0, 5);
}

function planWhen(plan) {
  const endDate = plan.end_date || plan.viewing_date;
  const endLabel = endDate !== plan.viewing_date ? `${formatDate(endDate)} ` : "";
  return `${formatDate(plan.viewing_date)} · ${formatClock(plan.start_time)} – ${endLabel}${formatClock(plan.end_time)}`;
}

let toastTimer;
function toast(message) {
  element("toast").textContent = message;
  element("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { element("toast").hidden = true; }, 8000);
}

function showView() {
  const plansVisible = location.hash === "#plans";
  element("chat-view").hidden = plansVisible;
  element("plans-view").hidden = !plansVisible;
  element("page-label").textContent = plansVisible ? "관람 계획" : "영화 찾기";
  document.querySelectorAll("[data-view]").forEach((link) => {
    const active = link.dataset.view === (plansVisible ? "plans" : "chat");
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (plansVisible) loadPlans();
}

function setChatBusy(busy) {
  state.busy = busy;
  element("send-message").disabled = busy;
  element("new-chat").disabled = busy;
  element("example-message").disabled = busy;
  element("chat-progress").hidden = !busy;
  element("conversation").setAttribute("aria-busy", String(busy));
}

function appendMessage(className, content) {
  element("chat-welcome").hidden = true;
  const message = createElement("article", `message ${className}`);
  message.append(content);
  element("conversation").append(message);
  return message;
}

function movieCard(movie, theaters) {
  const card = createElement("div", "movie-card");
  card.append(createElement("h3", "", movie.title));
  const metadata = [...(movie.genres || []), movie.age_rating].filter(Boolean);
  if (metadata.length) card.append(createElement("p", "movie-meta", metadata.join(" · ")));
  card.append(createElement("p", "movie-time duration", `러닝타임 ${movie.runtime_minutes}분`));
  if (movie.calculated_finish) card.append(createElement("p", "movie-time", `${formatClock(movie.calculated_start)} 시작 기준 ${formatClock(movie.calculated_finish)} 종료`));
  if (movie.latest_start) card.append(createElement("p", "movie-time", `종료 제한을 맞추려면 늦어도 ${formatClock(movie.latest_start)} 시작`));
  card.append(createButton("계획으로 저장", "button secondary", () => openPlanDialog({
    movie_code: movie.movie_code,
    title: movie.title,
    viewing_date: movie.calculated_start?.slice(0, 10) || "",
    start_time: movie.calculated_start ? formatClock(movie.calculated_start) : "",
    end_date: movie.calculated_finish?.slice(0, 10) || "",
    end_time: movie.calculated_finish ? formatClock(movie.calculated_finish) : "",
    theater_name: null,
  }, theaters)));
  return card;
}

function renderAssistant(data) {
  const result = data.response;
  const body = createElement("div");
  body.append(createElement("p", "", result.message));
  for (const warning of data.warnings || []) body.append(createElement("p", "notice", warning));
  if (data.audit) {
    const { verdict, diagnosis } = data.audit;
    const audit = createElement("details", "result-details");
    const labels = { normal: "이상 없음", anomaly: "이상 감지", indeterminate: "판정 불가" };
    audit.append(createElement("summary", "", `실행 감사 · ${labels[verdict.status]} · 경고 ${verdict.findings.length}건`));
    for (const finding of verdict.findings) {
      audit.append(createElement("p", "notice", finding.message));
      audit.append(createElement("p", "movie-meta", `근거 이벤트: ${finding.event_ids.join(", ")}`));
    }
    for (const missing of verdict.missing_evidence) audit.append(createElement("p", "", missing));
    if (diagnosis.status === "completed") {
      audit.append(createElement("h3", "", "LLM 원인 진단"));
      diagnosis.sentences.forEach((sentence) => audit.append(createElement("p", "", sentence)));
    } else if (diagnosis.status === "failed") {
      audit.append(createElement("p", "notice", "원인 진단을 완료하지 못했습니다. 규칙 판정과 원본 로그는 보존됩니다."));
    }
    body.append(audit);
  }
  if (result.clarification_questions.length) {
    const questions = createElement("ul", "question-list");
    result.clarification_questions.forEach((question) => questions.append(createElement("li", "", question)));
    body.append(questions);
  }
  if (result.recommendations.length) {
    body.append(createElement("p", "movie-meta", "러닝타임으로 계산한 후보예요. 실제 상영 시간은 영화관에서 확인해 주세요."));
    const grid = createElement("div", "movie-grid");
    result.recommendations.forEach((movie) => grid.append(movieCard(movie, result.theaters)));
    body.append(grid);
  }
  if (result.theaters.length) {
    const details = createElement("details", "result-details");
    details.append(createElement("summary", "", `주변 영화관 ${result.theaters.length}곳`));
    const list = createElement("ul", "theater-list");
    result.theaters.forEach((theater) => {
      const item = createElement("li");
      item.append(createElement("strong", "", theater.name));
      try {
        const url = new URL(theater.url);
        if (["http:", "https:"].includes(url.protocol)) {
          const link = createElement("a", "", "위치 보기");
          link.href = url.href;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          item.append(link);
        }
      } catch {
        // 확인되지 않은 주소는 링크로 표시하지 않는다.
      }
      item.append(createElement("p", "", theater.address));
      list.append(item);
    });
    details.append(list);
    body.append(details);
  }
  if (result.notices.length || result.excluded.length || result.pending.length) {
    const details = createElement("details", "result-details");
    details.append(createElement("summary", "", "판단 기준과 확인할 내용"));
    result.notices.forEach((notice) => details.append(createElement("p", "", notice)));
    for (const [heading, movies] of [["제외한 후보", result.excluded], ["추가 확인이 필요한 후보", result.pending]]) {
      if (!movies.length) continue;
      details.append(createElement("h3", "", heading));
      const list = createElement("ul");
      movies.forEach((movie) => list.append(createElement("li", "", `${movie.title} · ${[...(movie.reasons || []), ...(movie.unresolved_constraints || [])].join(" ")}`)));
      details.append(list);
    }
    body.append(details);
  }
  return body;
}

async function sendMessage(event) {
  event.preventDefault();
  const message = element("message").value.trim();
  if (!message || state.busy) return;
  appendMessage("user-message", createElement("p", "", message));
  element("message").value = "";
  setChatBusy(true);
  const execution = executionPanel();
  const body = createElement("div");
  body.append(execution.node);
  const reply = appendMessage("assistant-message", body);
  try {
    const data = await streamChat(message, execution.update);
    storeSession(data.session_id);
    execution.finish();
    body.prepend(renderAssistant(data));
    reply.scrollIntoView({ block: "start" });
  } catch (error) {
    if (error.sessionId) storeSession(error.sessionId);
    execution.finish(true);
    const notice = createElement("p", "error-box", error.message);
    notice.setAttribute("role", "alert");
    body.prepend(notice);
    reply.scrollIntoView({ block: "start" });
  } finally {
    setChatBusy(false);
    element("message").focus({ preventScroll: true });
  }
}

function renderPlanNotice() {
  element("plans-status").replaceChildren();
  if (!state.planNotice) return;
  const notice = createElement("div", "notice");
  notice.append(createElement("p", "", state.planNotice.message));
  const list = createElement("ul");
  state.planNotice.overlapping_plans.forEach((plan) => list.append(createElement("li", "", `${plan.title} · ${planWhen(plan)}`)));
  notice.append(list);
  element("plans-status").append(notice);
}

function renderPlans() {
  element("plans-list").replaceChildren();
  element("plans-empty").hidden = state.total !== 0;
  for (const plan of state.plans) {
    const card = createElement("article", "plan-card");
    const main = createElement("div", "plan-main");
    main.append(createElement("p", "plan-date", planWhen(plan)), createElement("h2", "", plan.title));
    if (plan.theater_name) main.append(createElement("p", "plan-sub", plan.theater_name));
    const created = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", dateStyle: "medium", timeStyle: "short" }).format(new Date(plan.created_at));
    main.append(createElement("p", "plan-created", `저장일 ${created}`));
    const actions = createElement("div", "plan-actions");
    actions.append(createButton("수정", "button secondary", () => editPlan(plan.plan_id)), createButton("삭제", "delete-link", () => openDeleteDialog(plan)));
    card.append(main, actions);
    element("plans-list").append(card);
  }
  element("plans-pagination").hidden = state.total <= PAGE_SIZE;
  element("page-info").textContent = `${state.total}개 계획 · ${Math.floor(state.offset / PAGE_SIZE) + 1}페이지`;
  element("previous-page").disabled = state.offset === 0;
  element("next-page").disabled = state.offset + state.plans.length >= state.total;
  renderPlanNotice();
}

async function loadPlans() {
  const version = ++state.planLoadVersion;
  state.planLoading = true;
  element("refresh-plans").disabled = true;
  element("plans-status").textContent = "관람 계획을 불러오고 있어요.";
  try {
    const data = await api(`/api/plans?limit=${PAGE_SIZE}&offset=${state.offset}`);
    if (version !== state.planLoadVersion) return;
    if (state.offset > 0 && state.offset >= data.total) {
      state.offset = Math.max(0, Math.floor((Math.max(1, data.total) - 1) / PAGE_SIZE) * PAGE_SIZE);
      return loadPlans();
    }
    state.plans = data.items;
    state.total = data.total;
    renderPlans();
  } catch (error) {
    if (version === state.planLoadVersion) element("plans-status").replaceChildren(createElement("p", "error-box", error.message));
  } finally {
    if (version === state.planLoadVersion) {
      state.planLoading = false;
      element("refresh-plans").disabled = false;
    }
  }
}

function openPlanDialog(plan, theaters = []) {
  if (state.mutating) return;
  state.selectedPlan = plan;
  element("plan-form").reset();
  element("selected-movie").textContent = plan.title;
  element("plan-dialog-title").textContent = plan.plan_id ? "관람 계획 수정" : "관람 계획 저장";
  element("save-plan").textContent = plan.plan_id ? "수정 완료" : "계획 저장";
  const form = element("plan-form");
  ["viewing_date", "start_time", "end_time", "end_date", "theater_name"].forEach((name) => {
    const value = plan[name] || (name === "end_date" ? plan.viewing_date : "");
    form.elements.namedItem(name).value = name.endsWith("time") ? value.slice(0, 5) : value;
  });
  element("theater-options").replaceChildren(...theaters.map((theater) => {
    const option = document.createElement("option");
    option.value = theater.name;
    return option;
  }));
  element("plan-form-error").hidden = true;
  element("plan-dialog").showModal();
}

async function editPlan(planId) {
  if (state.mutating || state.planLoading) return;
  state.planLoading = true;
  try {
    openPlanDialog(await api(`/api/plans/${encodeURIComponent(planId)}`));
  } catch (error) {
    toast(error.message);
  } finally {
    state.planLoading = false;
  }
}

function setDialogBusy(dialogId, busy) {
  state.mutating = busy;
  element(dialogId).querySelectorAll("button,input").forEach((control) => { control.disabled = busy; });
}

async function savePlan(event) {
  event.preventDefault();
  if (state.mutating || !state.selectedPlan) return;
  const form = element("plan-form");
  const values = Object.fromEntries(new FormData(form));
  if (`${values.end_date}T${values.end_time}` <= `${values.viewing_date}T${values.start_time}`) {
    element("plan-form-error").textContent = "종료 일시는 시작 일시보다 뒤여야 해요.";
    element("plan-form-error").hidden = false;
    return;
  }
  const selected = state.selectedPlan;
  const body = { ...values, movie_code: selected.movie_code, title: selected.title, theater_name: values.theater_name.trim() || null };
  setDialogBusy("plan-dialog", true);
  element("plan-form-error").hidden = true;
  try {
    const path = selected.plan_id ? `/api/plans/${encodeURIComponent(selected.plan_id)}` : "/api/plans";
    const data = await api(path, { method: selected.plan_id ? "PUT" : "POST", body: JSON.stringify(body) });
    state.planNotice = data.overlapping_plans.length ? data : null;
    state.offset = 0;
    element("plan-dialog").close();
    toast(selected.plan_id ? "관람 계획을 수정했어요." : "관람 계획을 저장했어요.");
    if (location.hash === "#plans") await loadPlans();
    else location.hash = "plans";
  } catch (error) {
    element("plan-form-error").textContent = error.message;
    element("plan-form-error").hidden = false;
  } finally {
    setDialogBusy("plan-dialog", false);
  }
}

function openDeleteDialog(plan) {
  if (state.mutating) return;
  state.deletingPlan = plan;
  element("delete-plan-name").textContent = `${plan.title} · ${planWhen(plan)}`;
  element("delete-error").hidden = true;
  element("delete-dialog").showModal();
}

async function deletePlan() {
  if (state.mutating || !state.deletingPlan) return;
  setDialogBusy("delete-dialog", true);
  try {
    await api(`/api/plans/${encodeURIComponent(state.deletingPlan.plan_id)}`, { method: "DELETE" });
    state.planNotice = null;
    element("delete-dialog").close();
    toast("관람 계획을 삭제했어요.");
    await loadPlans();
  } catch (error) {
    element("delete-error").textContent = error.message;
    element("delete-error").hidden = false;
  } finally {
    setDialogBusy("delete-dialog", false);
  }
}

element("chat-form").addEventListener("submit", sendMessage);
element("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!state.busy) element("chat-form").requestSubmit();
  }
});
element("example-message").addEventListener("click", () => {
  element("message").value = "토요일 오후 3시 이후 강남에서 영화를 보고 오후 7시 전에 끝내고 싶어";
  element("message").focus();
});
element("new-chat").addEventListener("click", () => {
  if (state.busy) return;
  storeSession(null);
  element("conversation").replaceChildren();
  element("chat-welcome").hidden = false;
  element("message").value = "";
  location.hash = "chat";
  element("message").focus();
});
element("plan-form").addEventListener("submit", savePlan);
element("confirm-delete").addEventListener("click", deletePlan);
element("refresh-plans").addEventListener("click", () => { state.planNotice = null; loadPlans(); });
element("previous-page").addEventListener("click", () => {
  if (!state.planLoading && state.offset > 0) { state.offset -= PAGE_SIZE; loadPlans(); }
});
element("next-page").addEventListener("click", () => {
  if (!state.planLoading && state.offset + PAGE_SIZE < state.total) { state.offset += PAGE_SIZE; loadPlans(); }
});
document.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => {
  if (!state.mutating) element(button.dataset.close).close();
}));
document.querySelectorAll("dialog").forEach((dialog) => dialog.addEventListener("cancel", (event) => {
  if (state.mutating) event.preventDefault();
}));
window.addEventListener("hashchange", showView);
showView();
