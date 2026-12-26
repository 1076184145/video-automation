import { API } from "./api.js";
import { excludeDamagedRange } from "./damaged-range.js";
import { syncKeptTranscript } from "./transcript-editor.js";
import { confirmAction } from "./confirm-dialog.js";
import { formatClipTimeInput, parseClipTime } from "./clip-time.js";
import { icon } from "./icons.js";
import { renderAiDisclosure } from "./ai-disclosure.js";
import { providerErrorMessageKey } from "./provider-errors.js";
import { language, localizedErrorMessage, t } from "./i18n.js";
import { animateContentRefresh, removeWithMotion } from "./motion.js";
import { clearReviewDraft, createDraftSaver, loadReviewDraft } from "./review-drafts.js";
import { setButtonLoading, showToast } from "./toast.js";
import { escapeHtml, formatTime } from "./utils.js";
export function renderClips(cuts, feedback, llmStatus = { configured: true }) {
  const clips = cuts?.clips || [];
  if (!clips.length) return `<div class="empty">${t("job.no_clips")}</div>`;
  const feedbackByClip = clipFeedbackMap(feedback);
  return `
    <details class="ai-cut-draft-editor">
      <summary>${t("job.ai_cut_draft_title")}</summary>
      <p class="muted">${t("job.ai_cut_draft_hint")}</p>
      ${llmStatus.configured
        ? (llmStatus.local
          ? `<div class="notice ai-disclosure">${t("ai.local_text")}</div>`
          : renderAiDisclosure("text"))
        : `<div class="notice warning">${escapeHtml(t(llmStatus.messageKey || "ai.error.llm_model_missing"))}</div>`}
      <label class="field" for="ai-cut-draft-instruction">${t("job.ai_cut_draft_instruction")}
        <textarea id="ai-cut-draft-instruction" maxlength="500" rows="2"></textarea>
      </label>
      <div class="clip-toolbar">
        <button class="button compact-button" id="generate-ai-cut-draft" type="button" ${llmStatus.configured ? "" : "disabled"}>${t("job.ai_cut_draft_generate")}</button>
        <button class="button compact-button" id="load-ai-cut-draft" type="button" disabled>${t("job.ai_cut_draft_load")}</button>
        <div id="ai-cut-draft-message" role="status" aria-live="polite"></div>
      </div>
      <div id="ai-cut-draft-result"></div>
    </details>
    <details class="damaged-range-editor">
      <summary>${t("job.damage_range")}</summary>
      <p class="muted">${t("job.damage_help")}</p>
      <div class="clip-toolbar">
        <label class="field">${t("job.start")} <input id="damage-start" type="text" inputmode="decimal" placeholder="0:10.5" /></label>
        <label class="field">${t("job.end")} <input id="damage-end" type="text" inputmode="decimal" placeholder="0:12.5" /></label>
        <button class="button danger" id="exclude-damaged-range" type="button">${t("job.damage_apply")}</button>
      </div>
      <p id="damage-range-message" role="status" aria-live="polite"></p>
    </details>
    <div class="clip-toolbar">
      <div class="clip-toolbar-group" role="group" aria-label="${t("job.clip_tools_edit")}">
        <button class="button compact-button" id="add-clip" type="button" title="${t("job.add_clip_hint")}">${t("job.add_clip")}</button>
        <button class="button compact-button" id="undo-clips" type="button" disabled title="${t("job.undo_hint")}">${t("job.undo")}</button>
        <button class="button compact-button" id="redo-clips" type="button" disabled title="${t("job.redo_hint")}">${t("job.redo")}</button>
      </div>
      <div class="clip-toolbar-group" role="group" aria-label="${t("job.clip_tools_selection")}">
        <button class="button compact-button" id="clear-clip-selection" type="button">${t("job.batch_clear_selection")}</button>
        <button class="button compact-button" id="batch-keep-clips" type="button" title="${t("job.batch_keep_hint")}">${t("job.batch_keep")}</button>
        <button class="button compact-button" id="batch-drop-clips" type="button" title="${t("job.batch_drop_hint")}">${t("job.batch_drop")}</button>
        <button class="button compact-button danger" id="batch-delete-clips" type="button" title="${t("job.batch_delete_hint")}">${t("job.batch_delete")}</button>
      </div>
      <button class="button primary clip-toolbar-save" id="save-cuts" type="button" title="${t("job.save_cuts_hint")}">${t("job.save_cuts")}</button>
      <div id="clip-editor-message" role="status"></div>
    </div>
    <div class="clip-editor-horizontal-control">
      <span class="clip-editor-scroll-hint">${t("job.horizontal_scroll")}${icon("arrow_right")}</span>
      <div class="clip-editor-horizontal-scroll" data-clip-horizontal-scroll tabindex="0" aria-label="${t("job.horizontal_scroll")}">
        <div class="clip-editor-horizontal-track"></div>
      </div>
    </div>
    <div class="clip-editor-wrapper" data-clip-editor-scroll>
    <table class="table clip-editor"><thead><tr><th><input type="checkbox" id="select-all-clips" aria-label="${t("job.select_all_clips")}" /></th><th>#</th><th>${t("job.keep")}</th><th>${t("job.start")}</th><th>${t("job.end")}</th><th>${t("common.duration")}</th><th>${t("job.score")}</th><th>${t("job.scenes")}</th><th>${t("job.reason")}</th><th>${t("job.content")}</th><th>${t("job.actions")}</th></tr></thead><tbody id="clip-editor-body">
    ${clips.map((clip, index) => renderClipRow(clip, index, feedbackByClip.get(clipKey(clip)))).join("")}
  </tbody></table></div>`;
}

export function renderClipRow(clip, index, feedback) {
  const score = clip.final_score ?? clip.content_score ?? "-";
  const semanticReasons = Array.isArray(clip.semantic_reasons) ? clip.semantic_reasons.filter(Boolean).join(" / ") : "";
  const scoreTitle = semanticReasons ? `${t("job.semantic_reason")}: ${semanticReasons}` : t("job.score");
  const key = clipKey(clip);
  const feedbackAction = feedback?.action || "";
  return `<tr data-clip-row data-clip-key="${escapeHtml(key)}" data-feedback-action="${escapeHtml(feedbackAction)}" data-motion-item draggable="true">
    <td><input type="checkbox" class="clip-select" data-clip-select aria-label="${t("job.select_clip")}" /></td>
    <td>${index + 1}</td>
    <td><label class="check" style="padding:4px;border:none;background:transparent;box-shadow:none;"><input type="checkbox" data-field="keep" ${clip.keep === false ? "" : "checked"} /></label></td>
    <td><input class="time-input" type="text" inputmode="text" data-field="start" value="${formatClipTimeInput(clip.start || 0, 3, language())}" title="${t("job.time_format_hint")}" /></td>
    <td><input class="time-input" type="text" inputmode="text" data-field="end" value="${formatClipTimeInput(clip.end || 0, 3, language())}" title="${t("job.time_format_hint")}" /></td>
    <td>${formatTime(clip.duration)}</td>
    <td><span class="badge optional" title="${escapeHtml(scoreTitle)}">${escapeHtml(String(score))}</span></td>
    <td>${clip.scene_count || 0}</td>
    <td><input class="reason-input" type="text" data-field="reason" value="${escapeHtml(clip.reason || "manual edit")}" /></td>
    <td><textarea class="content-input" data-field="content" data-original="${escapeHtml(clip.transcript_text || "")}" data-subtitle-override="${clip.subtitle_override ? "1" : ""}">${escapeHtml(clip.subtitle_text || clip.transcript_text || "")}</textarea></td>
    <td class="clip-actions">
      <button class="button compact-button" type="button" data-seek-clip="${Number(clip.start || 0)}" title="${t("job.play_clip")}" aria-label="${t("job.play_clip")}">${icon("play")}</button>
      <button class="button compact-button feedback-button ${feedbackAction === "accepted" ? "active accepted" : ""}" type="button" data-clip-feedback="accepted" title="${t("job.feedback_accept")}">${t("job.feedback_accept_short")}</button>
      <button class="button compact-button feedback-button ${feedbackAction === "rejected" ? "active rejected" : ""}" type="button" data-clip-feedback="rejected" title="${t("job.feedback_reject")}">${t("job.feedback_reject_short")}</button>
      <button class="button compact-button danger" type="button" data-remove-clip>${t("common.delete")}</button>
    </td>
  </tr>`;
}

function clipKey(clip) {
  return `${Number(clip?.start || 0).toFixed(3)}-${Number(clip?.end || 0).toFixed(3)}`;
}

function clipFeedbackMap(feedback) {
  const map = new Map();
  const items = Array.isArray(feedback?.items) ? feedback.items : [];
  items.forEach((item) => {
    if (item?.clip_key) map.set(String(item.clip_key), item);
  });
  return map;
}

export function bindClipEditor(root, jobName, reload, setEditing, seekPreview = () => {}, getCutsVersion = () => null, onCutsSaved = () => {}) {
  let draggedRow = null;
  let aiProposal = null;
  function warnStaleAiProposal() {
    if (!aiProposal) return;
    const load = root.querySelector("#load-ai-cut-draft");
    if (aiBaselineMatchesRows(root, aiProposal.baseline)) {
      if (load) load.disabled = !Array.isArray(aiProposal.suggestions) || aiProposal.suggestions.length === 0;
      return;
    }
    if (load) load.disabled = true;
    showAiCutDraftMessage(root, t("job.ai_cut_draft_stale"), true);
  }
  let lastSelectedIndex = -1;
  let inputSnapshot = null;
  // A drag, or a delete waiting for its confirmation or removal animation, works on the rows across events and
  // awaits, so it freezes them from its start: the clips count as being edited (a page reload then keeps the
  // rows), and a reload this editor starts while one runs keeps them too.
  let rowOperations = 0;
  // A dragged row that left the page gets no dragend here; it no longer holds the rows.
  const rowOperationRunning = () => Boolean(draggedRow?.isConnected) || rowOperations > 0;
  const holdRowsDuring = async (operation) => {
    rowOperations += 1;
    setEditing(true);
    try {
      return await operation();
    } finally {
      rowOperations -= 1;
    }
  };
  // Set when the page closes this editor. A save, drag or delete still running then finishes without touching
  // the rows, the message or the draft: the page may show another view (or another job) by then, and reading its
  // rows would store them as this job's draft. Closing the editor stores the rows it had (draftSaver.dispose).
  let disposed = false;
  const draft = createDraftSaver(jobName, "cuts", () => collectEditedClips(root), 250, getCutsVersion);
  const draftSaver = {
    ...draft,
    schedule() {
      if (disposed) return;
      draft.schedule();
      syncKeptTranscript(root);
      warnStaleAiProposal();
    },
    flush() {
      if (!disposed) draft.flush();
    },
  };
  const history = createClipHistory(root, () => {
    const damageMessage = root.querySelector("#damage-range-message");
    if (damageMessage) damageMessage.textContent = "";
    setEditing(true);
    draftSaver.schedule();
    setClipMessage(t("job.undo_redo_changed"));
  });
  const disposeHorizontalScroll = bindClipHorizontalScroll(root);
  const handler = async (e) => {
    if (e.target?.closest?.(".damaged-range-editor summary")) {
      // Freeze background table replacement while entering source timestamps.
      setEditing(true);
      return;
    }
    const selectBox = e.target?.closest?.("[data-clip-select]");
    if (selectBox) {
      handleClipSelection(root, selectBox, e.shiftKey, lastSelectedIndex);
      lastSelectedIndex = clipRowIndex(selectBox.closest("[data-clip-row]"));
      return;
    }
    if (e.target?.id === "select-all-clips") {
      setClipSelection(root, e.target.checked);
      lastSelectedIndex = -1;
      return;
    }
    if (e.target.id === "undo-clips") {
      history.undo();
      return;
    }
    if (e.target.id === "redo-clips") {
      history.redo();
      return;
    }
    const feedbackButton = e.target?.closest?.("[data-clip-feedback]");
    if (feedbackButton) {
      await saveClipFeedback(jobName, feedbackButton);
      return;
    }
    const seekButton = e.target?.closest?.("[data-seek-clip]");
    if (seekButton) {
      seekPreview(Number(seekButton.dataset.seekClip || 0));
      return;
    }
    if (e.target.id === "exclude-damaged-range") {
      const message = root.querySelector("#damage-range-message");
      const start = parseClipTime(root.querySelector("#damage-start")?.value);
      const end = parseClipTime(root.querySelector("#damage-end")?.value);
      try {
        collectEditedClips(root); // Refuse to transform invalid unsaved row times.
        const result = excludeDamagedRange(collectClipHistory(root), start, end);
        if (!result.affected) {
          message.textContent = t("job.damage_no_overlap");
          return;
        }
        history.push();
        root.querySelector("#clip-editor-body").innerHTML = result.clips.map((clip, index) => renderClipRow(clip, index)).join("");
        refreshClipRowNumbers(root);
        setEditing(true);
        draftSaver.schedule();
        message.textContent = t("job.damage_done").replace("{count}", String(result.affected));
      } catch {
        message.textContent = t("job.damage_invalid");
      }
      return;
    }
    if (e.target.id === "add-clip") {
      const body = document.getElementById("clip-editor-body");
      if (!body) return;
      history.push();
      setEditing(true);
      const rows = Array.from(body.querySelectorAll("[data-clip-row]"));
      const lastEnd = parseClipTime(rows.at(-1)?.querySelector('[data-field="end"]')?.value || "0");
      body.insertAdjacentHTML("beforeend", renderClipRow({ start: lastEnd, end: lastEnd + 5, duration: 5, reason: "manual edit" }, rows.length));
      draftSaver.schedule();
    } else if (e.target.id === "clear-clip-selection") {
      setClipSelection(root, false);
      lastSelectedIndex = -1;
    } else if (e.target.id === "batch-keep-clips" || e.target.id === "batch-drop-clips") {
      const rows = selectedClipRows(root);
      if (!rows.length) return showToast(t("job.no_selected_clips"), "warning");
      const keep = e.target.id === "batch-keep-clips";
      history.push();
      rows.forEach((row) => {
        const checkbox = row.querySelector('[data-field="keep"]');
        if (checkbox) checkbox.checked = keep;
      });
      setEditing(true);
      draftSaver.schedule();
      setClipMessage(t(keep ? "job.batch_keep_done" : "job.batch_drop_done"));
    } else if (e.target.id === "batch-delete-clips") {
      const rows = selectedClipRows(root);
      if (!rows.length) return showToast(t("job.no_selected_clips"), "warning");
      await holdRowsDuring(async () => {
        const confirmed = await confirmAction(t("job.batch_delete_confirm").replace("{count}", String(rows.length)), {
          title: t("job.batch_delete"),
          confirmLabel: t("common.delete"),
          cancelLabel: t("common.cancel"),
        });
        if (!confirmed || disposed) return;
        history.push();
        await Promise.all(rows.map((row) => removeWithMotion(row, { collapse: false })));
        if (disposed) return;
        refreshClipRowNumbers(root);
        setEditing(true);
        draftSaver.schedule();
        setClipMessage(t("job.batch_delete_done").replace("{count}", String(rows.length)));
      });
    } else if (e.target.id === "reload-latest-cuts") {
      const confirmed = await confirmAction(t("job.cuts_version_discard_confirm"), {
        title: t("job.cuts_version_reload"),
        confirmLabel: t("job.cuts_version_reload"),
        cancelLabel: t("common.cancel"),
      });
      if (!confirmed) return;
      draftSaver.cancel();
      clearReviewDraft(jobName, "cuts");
      await reload();
    } else if (e.target.id === "save-cuts") {
      const button = e.target;
      const expectedVersion = getCutsVersion();
      setButtonLoading(button, true, t("common.loading"));
      try {
        const clips = collectEditedClips(root);
        draftSaver.flush();
        const saved = await API.updateCuts(jobName, clips, expectedVersion);
        // This window's own save: its editor is now based on the version it just saved, including any edits
        // made while the save ran, so the next save does not conflict with this one.
        try { onCutsSaved(expectedVersion, saved?.cuts_version); } catch { /* the cuts themselves are saved */ }
        const submitted = JSON.stringify(clips);
        // Edits made after submission, up to the end of the page reload below, stay unsaved changes on the saved
        // version: written to the draft at once (the draft timer may not have fired yet), kept in the rows while
        // the page reloads, and named in the message.
        const keepLaterEdits = () => {
          if (disposed || !rowsDifferFrom(root, submitted)) return false;
          try { draftSaver.flush(); } catch { /* an in-progress invalid value: the rows keep it */ }
          setEditing(true);
          setClipMessage(escapeHtml(t("job.cuts_version_changed_during_save")));
          return true;
        };
        if (keepLaterEdits()) {
          // No preview render starts for a cut the user is still changing.
          showToast(t("job.cuts_version_changed_during_save"), "warning");
          return;
        }
        // A page closed during the save stored its rows as the draft: later edits in it are kept the same way.
        const closedDraft = disposed ? loadReviewDraft(jobName, "cuts") : null;
        if (closedDraft && JSON.stringify(closedDraft.data) !== submitted) return;
        draftSaver.cancel();
        aiProposal = null;
        const appliedLoad = disposed ? null : root.querySelector("#load-ai-cut-draft");
        if (appliedLoad) appliedLoad.disabled = true;
        clearReviewDraft(jobName, "cuts");
        let previewStarted = true;
        try {
          await API.rerunStage(jobName, "render_review");
        } catch {
          previewStarted = false;
        }
        const previewMessage = t(previewStarted ? "job.save_cuts_preview" : "job.cuts_version_preview_failed");
        if (keepLaterEdits()) {
          showToast(previewStarted ? t("job.cuts_version_changed_during_save") : previewMessage, "warning");
          await reload({ keepClipEdits: true });
          return;
        }
        if (previewStarted && !disposed) setClipMessage(previewMessage);
        showToast(previewMessage, previewStarted ? "success" : "warning");
        const rows = root.querySelector("#clip-editor-body");
        // A drag or delete still running keeps its rows through the reload; it marks its edit when it ends.
        await reload({ keepClipEdits: rowOperationRunning() });
        // The reload replaces the rows only if nothing was edited while it ran; rows it kept may hold such edits.
        if (root.querySelector("#clip-editor-body") === rows && keepLaterEdits()) {
          showToast(t("job.cuts_version_changed_during_save"), "warning");
        }
      } catch (error) {
        aiProposal = null;
        const code = error.payload?.error?.code;
        if (code === "cuts_version_conflict" || code === "cuts_version_required") {
          const message = t(code === "cuts_version_conflict" ? "job.cuts_version_conflict" : "job.cuts_version_required");
          if (!disposed) setClipMessage(`${escapeHtml(message)} <button type="button" id="reload-latest-cuts" class="button compact-button">${escapeHtml(t("job.cuts_version_reload"))}</button>`, true);
          showToast(message, "error");
        } else {
          const message = code === "video_in_use" ? t("job.save_video_in_use") : `${t("job.save_cuts_failed")}${error.message}`;
          if (!disposed) setClipMessage(escapeHtml(message), true);
          showToast(message, "error");
        }
      } finally {
        setButtonLoading(button, false);
      }
    } else if (e.target.id === "generate-ai-cut-draft") {
      const button = e.target;
      const expectedVersion = getCutsVersion();
      if (!expectedVersion) {
        showAiCutDraftMessage(root, t("job.ai_cut_draft_requires_version"), true);
        return;
      }
      const instruction = root.querySelector("#ai-cut-draft-instruction")?.value || "";
      aiProposal = null;
      clearAiCutDraftUi(root);
      setButtonLoading(button, true, t("common.loading"));
      try {
        const proposal = await API.generateAiCutDraft(jobName, {
          expected_version: expectedVersion,
          instruction
        });
        if (!button.isConnected || getCutsVersion() !== expectedVersion) return;
        aiProposal = proposal;
        renderAiCutDraftResult(root, proposal);
        warnStaleAiProposal();
        if (aiBaselineMatchesRows(root, proposal.baseline)) {
          showAiCutDraftMessage(root, t("job.ai_cut_draft_generated"));
        } else {
          showAiCutDraftMessage(root, t("job.ai_cut_draft_stale"), true);
          const load = root.querySelector("#load-ai-cut-draft");
          if (load) load.disabled = true;
        }
      } catch (error) {
        const code = error.payload?.error?.code;
        if (code === "cuts_version_conflict" || code === "cuts_version_required") {
          const message = t(code === "cuts_version_conflict" ? "job.cuts_version_conflict" : "job.cuts_version_required");
          const box = root.querySelector("#ai-cut-draft-message");
          if (box) box.innerHTML = `<div class="error">${escapeHtml(message)} <button type="button" id="reload-latest-cuts" class="button compact-button">${escapeHtml(t("job.cuts_version_reload"))}</button></div>`;
          showToast(message, "error");
        } else {
          const message = aiCutDraftErrorMessage(error);
          showAiCutDraftMessage(root, message, true);
          showToast(message, "error");
        }
      } finally {
        setButtonLoading(button, false);
      }
    } else if (e.target.id === "load-ai-cut-draft") {
      if (!aiProposal) return;
      if (getCutsVersion() !== aiProposal.cuts_version || !aiBaselineMatchesRows(root, aiProposal.baseline)) {
        showAiCutDraftMessage(root, t("job.ai_cut_draft_stale"), true);
        showToast(t("job.ai_cut_draft_stale"), "warning");
        return;
      }
      const rows = Array.from(root.querySelectorAll("[data-clip-row]"));
      const indices = [...new Set((aiProposal.suggestions || []).map((item) => Number(item.index)))]
        .filter((index) => Number.isInteger(index) && index >= 0 && index < rows.length)
        .sort((a, b) => b - a);
      if (!indices.length) {
        showToast(t("job.ai_cut_draft_no_suggestions"), "warning");
        return;
      }
      aiProposal = null;
      history.push();
      for (const index of indices) {
        rows[index].querySelector('[data-field="keep"]').checked = false;
      }
      refreshClipRowNumbers(root);
      setEditing(true);
      draftSaver.schedule();
      const loaded = t("job.ai_cut_draft_loaded").replace("{count}", String(indices.length));
      showAiCutDraftMessage(root, loaded);
      showToast(loaded, "success");
    } else if (e.target.closest("[data-remove-clip]")) {
      const row = e.target.closest("[data-clip-row]");
      history.push();
      await holdRowsDuring(async () => {
        await removeWithMotion(row, { collapse: false });
        if (disposed) return;
        refreshClipRowNumbers(root);
        draftSaver.schedule();
      });
    }
  };
  const dragStart = (event) => {
    const row = event.target?.closest?.("[data-clip-row]");
    if (!row || event.target?.closest?.("input, textarea, button, select, label")) {
      event.preventDefault();
      return;
    }
    history.push();
    draggedRow = row;
    setEditing(true); // from the start of the drag: dragover moves rows before dragend marks the edit
    row.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", "");
  };
  const dragOver = (event) => {
    if (!draggedRow) return;
    const row = event.target?.closest?.("[data-clip-row]");
    if (!row || row === draggedRow) return;
    event.preventDefault();
    const rect = row.getBoundingClientRect();
    const before = event.clientY < rect.top + rect.height / 2;
    row.parentNode.insertBefore(draggedRow, before ? row : row.nextSibling);
  };
  const dragEnd = () => {
    if (!draggedRow) return;
    draggedRow.classList.remove("dragging");
    draggedRow = null;
    refreshClipRowNumbers(root);
    setEditing(true);
    draftSaver.schedule();
    setClipMessage(t("job.clips_reordered"));
  };
  const drop = (event) => event.preventDefault();
  const beforeMutate = () => history.push();
  const historyCommand = (event) => {
    if (event.detail?.direction === "redo") history.redo();
    else history.undo();
  };
  const pointerDown = (event) => {
    const target = event.target?.closest?.('[data-field="keep"]');
    if (target) history.push();
  };
  const focusIn = (event) => {
    const target = event.target?.closest?.("[data-field]");
    if (!target || !target.closest("[data-clip-row]")) return;
    inputSnapshot = history.snapshot();
    target.dataset.historyCaptured = "0";
  };
  const inputHandler = (event) => {
    const target = event.target?.closest?.("[data-field]");
    if (!target || !target.closest("[data-clip-row]")) return;
    if (target.dataset.historyCaptured !== "1") {
      history.pushSnapshot(inputSnapshot);
      target.dataset.historyCaptured = "1";
    }
    setEditing(true);
    draftSaver.schedule();
  };
  const focusOut = (event) => {
    const target = event.target?.closest?.("[data-field]");
    if (!target) return;
    delete target.dataset.historyCaptured;
    inputSnapshot = null;
  };
  root.addEventListener("click", handler);
  root.addEventListener("clip-editor:before-mutate", beforeMutate);
  root.addEventListener("clip-editor:history", historyCommand);
  root.addEventListener("pointerdown", pointerDown);
  root.addEventListener("focusin", focusIn);
  root.addEventListener("input", inputHandler);
  root.addEventListener("focusout", focusOut);
  root.addEventListener("dragstart", dragStart);
  root.addEventListener("dragover", dragOver);
  root.addEventListener("drop", drop);
  root.addEventListener("dragend", dragEnd);
  return () => {
    root.removeEventListener("click", handler);
    root.removeEventListener("clip-editor:before-mutate", beforeMutate);
    root.removeEventListener("clip-editor:history", historyCommand);
    root.removeEventListener("pointerdown", pointerDown);
    root.removeEventListener("focusin", focusIn);
    root.removeEventListener("input", inputHandler);
    root.removeEventListener("focusout", focusOut);
    root.removeEventListener("dragstart", dragStart);
    root.removeEventListener("dragover", dragOver);
    root.removeEventListener("drop", drop);
    root.removeEventListener("dragend", dragEnd);
    disposeHorizontalScroll();
    disposed = true;
    draftSaver.dispose(); // stores a pending draft from this editor's rows, still on the page
  };
}

export function bindClipHorizontalScroll(root) {
  if (!root?.addEventListener || !root?.querySelector) return () => {};

  let syncing = false;
  const handleScroll = (event) => {
    const source = event.target;
    const isRail = source?.matches?.("[data-clip-horizontal-scroll]");
    const isEditor = source?.matches?.("[data-clip-editor-scroll]");
    if (!isRail && !isEditor) return;
    const target = root.querySelector(isRail ? "[data-clip-editor-scroll]" : "[data-clip-horizontal-scroll]");
    if (!target || syncing || target.scrollLeft === source.scrollLeft) return;
    syncing = true;
    target.scrollLeft = source.scrollLeft;
    syncing = false;
  };
  // The detail shell binds before asynchronous job data inserts the table, so
  // capture scrolls at the stable root instead of binding transient elements.
  root.addEventListener("scroll", handleScroll, true);

  return () => {
    root.removeEventListener("scroll", handleScroll, true);
  };
}

async function saveClipFeedback(jobName, button) {
  const row = button.closest("[data-clip-row]");
  if (!row) return;
  const requested = button.dataset.clipFeedback || "";
  const current = row.dataset.feedbackAction || "";
  const action = current === requested ? "clear" : requested;
  const payload = {
    clip_key: row.dataset.clipKey || "",
    action,
    index: clipRowIndex(row),
    start: parseClipTime(row.querySelector('[data-field="start"]')?.value || "0"),
    end: parseClipTime(row.querySelector('[data-field="end"]')?.value || "0"),
    reason: row.querySelector('[data-field="reason"]')?.value || "",
    text: row.querySelector('[data-field="content"]')?.value || "",
  };
  setButtonLoading(button, true);
  try {
    await API.saveClipFeedback(jobName, payload);
    applyClipFeedbackState(row, action);
    showToast(t(action === "clear" ? "job.feedback_cleared" : "job.feedback_saved"), "success");
  } catch (error) {
    showToast(`${t("job.feedback_failed")}${error.message}`, "error");
  } finally {
    setButtonLoading(button, false);
  }
}

function applyClipFeedbackState(row, action) {
  const value = action === "clear" ? "" : action;
  row.dataset.feedbackAction = value;
  row.querySelectorAll("[data-clip-feedback]").forEach((button) => {
    const active = value && button.dataset.clipFeedback === value;
    button.classList.toggle("active", Boolean(active));
    button.classList.toggle("accepted", active && value === "accepted");
    button.classList.toggle("rejected", active && value === "rejected");
  });
}

function createClipHistory(root, onRestore) {
  const undoStack = [];
  const redoStack = [];
  const limit = 80;
  const entry = (clips) => ({ key: JSON.stringify(clips), clips: clips.map((clip) => ({ ...clip })) });
  const snapshot = () => collectClipHistory(root);
  const updateButtons = () => {
    const undo = root.querySelector("#undo-clips");
    const redo = root.querySelector("#redo-clips");
    if (undo) undo.disabled = undoStack.length < 1;
    if (redo) redo.disabled = redoStack.length < 1;
  };
  const restore = (clips) => {
    const body = root.querySelector("#clip-editor-body");
    if (!body) return;
    body.innerHTML = clips.map((clip, index) => renderClipRow(clip, index)).join("");
    refreshClipRowNumbers(root);
    animateContentRefresh(body);
    updateButtons();
    onRestore?.();
  };
  const pushSnapshot = (clips) => {
    if (!Array.isArray(clips) || !clips.length) return;
    const next = entry(clips);
    if (undoStack.at(-1)?.key === next.key) return;
    undoStack.push(next);
    if (undoStack.length > limit) undoStack.shift();
    redoStack.length = 0;
    updateButtons();
  };
  const undo = () => {
    const previous = undoStack.pop();
    if (!previous) return;
    redoStack.push(entry(snapshot()));
    restore(previous.clips);
    showToast(t("job.undo_done"), "success");
  };
  const redo = () => {
    const next = redoStack.pop();
    if (!next) return;
    undoStack.push(entry(snapshot()));
    restore(next.clips);
    showToast(t("job.redo_done"), "success");
  };
  updateButtons();
  return { push: () => pushSnapshot(snapshot()), pushSnapshot, snapshot, undo, redo };
}

export function refreshClipRowNumbers(root = document) {
  root.querySelectorAll("[data-clip-row]").forEach((row, index) => {
    const cell = row.querySelector("td:nth-child(2)");
    if (cell) cell.textContent = String(index + 1);
  });
  syncSelectAllClips(root);
}

export function clipFromRow(row) {
  const start = parseClipTime(row.querySelector('[data-field="start"]')?.value);
  const end = parseClipTime(row.querySelector('[data-field="end"]')?.value);
  return {
    keep: row.querySelector('[data-field="keep"]')?.checked !== false,
    start,
    end,
    duration: Number.isFinite(start) && Number.isFinite(end) ? Math.max(0, end - start) : 0,
    reason: row.querySelector('[data-field="reason"]')?.value || "manual split",
    content_score: row.querySelector("td:nth-child(7)")?.textContent?.trim() || "",
    scene_count: Number(row.querySelector("td:nth-child(8)")?.textContent?.trim() || 0),
    transcript_text: row.querySelector('[data-field="content"]')?.value || "",
    subtitle_text: row.querySelector('[data-field="content"]')?.value || "",
    subtitle_override: row.querySelector('[data-field="content"]')?.dataset.subtitleOverride === "1",
    ...collectEditedSubtitle(row)
  };
}

function collectClipHistory(root = document) {
  return Array.from(root.querySelectorAll("[data-clip-row]")).map((row) => clipFromRow(row));
}

function selectedClipRows(root = document) {
  return Array.from(root.querySelectorAll("[data-clip-row]")).filter((row) => row.querySelector("[data-clip-select]")?.checked);
}

function setClipSelection(root = document, selected) {
  root.querySelectorAll("[data-clip-row]").forEach((row) => {
    const checkbox = row.querySelector("[data-clip-select]");
    if (checkbox) checkbox.checked = selected;
    row.classList.toggle("selected-row", selected);
  });
  syncSelectAllClips(root);
}

function handleClipSelection(root, checkbox, shiftKey, lastSelectedIndex) {
  const row = checkbox.closest("[data-clip-row]");
  const currentIndex = clipRowIndex(row);
  if (shiftKey && lastSelectedIndex >= 0 && currentIndex >= 0) {
    const [start, end] = [lastSelectedIndex, currentIndex].sort((a, b) => a - b);
    const rows = Array.from(root.querySelectorAll("[data-clip-row]"));
    for (let index = start; index <= end; index += 1) {
      const target = rows[index]?.querySelector("[data-clip-select]");
      if (target) target.checked = checkbox.checked;
      rows[index]?.classList.toggle("selected-row", checkbox.checked);
    }
  } else {
    row?.classList.toggle("selected-row", checkbox.checked);
  }
  syncSelectAllClips(root);
}

function clipRowIndex(row) {
  if (!row) return -1;
  return Array.from(row.parentNode?.querySelectorAll("[data-clip-row]") || []).indexOf(row);
}

function syncSelectAllClips(root = document) {
  const selectAll = root.querySelector("#select-all-clips");
  if (!selectAll) return;
  const rows = Array.from(root.querySelectorAll("[data-clip-row]"));
  const selected = rows.filter((row) => row.querySelector("[data-clip-select]")?.checked).length;
  selectAll.checked = rows.length > 0 && selected === rows.length;
  selectAll.indeterminate = selected > 0 && selected < rows.length;
}

function collectEditedClips(root = document) {
  return Array.from(root.querySelectorAll("[data-clip-row]")).map((row, index) => {
    const start = parseClipTime(row.querySelector('[data-field="start"]')?.value);
    const end = parseClipTime(row.querySelector('[data-field="end"]')?.value);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
      throw new Error(`clip ${index + 1} start/end is invalid`);
    }
    return {
      start,
      end,
      keep: Boolean(row.querySelector('[data-field="keep"]')?.checked),
      reason: row.querySelector('[data-field="reason"]')?.value || "manual edit",
      ...collectEditedSubtitle(row)
    };
  });
}

// True if the rows no longer hold the clips serialized in `submitted`, or hold a value that is not a valid clip
// yet (an edit in progress).
function rowsDifferFrom(root, submitted) {
  try {
    return JSON.stringify(collectEditedClips(root)) !== submitted;
  } catch {
    return true;
  }
}

function collectEditedSubtitle(row) {
  const input = row.querySelector('[data-field="content"]');
  if (!input) return {};
  const value = input.value.trim();
  const original = String(input.dataset.original || "").trim();
  const existingOverride = input.dataset.subtitleOverride === "1";
  if (!existingOverride && value === original) return {};
  return {
    transcript_text: value,
    subtitle_text: value,
    subtitle_override: true
  };
}
function showAiCutDraftMessage(root, message, isError = false) {
  const box = root.querySelector("#ai-cut-draft-message");
  if (!box) return;
  box.innerHTML = `<div class="${isError ? "error" : "notice"}">${escapeHtml(message)}</div>`;
}

function clearAiCutDraftUi(root) {
  showAiCutDraftMessage(root, "");
  const result = root.querySelector("#ai-cut-draft-result");
  if (result) result.innerHTML = "";
  const load = root.querySelector("#load-ai-cut-draft");
  if (load) load.disabled = true;
}

function aiCutDraftErrorMessage(error) {
  const code = error.payload?.error?.code || "";
  const providerKey = providerErrorMessageKey(error.message, code);
  if (providerKey && t(providerKey) !== providerKey) return t(providerKey);
  return localizedErrorMessage(error, `${t("job.ai_cut_draft_failed")}${error.message}`);
}

function aiBaselineMatchesRows(root, baseline) {
  if (!Array.isArray(baseline)) return false;
  const rows = Array.from(root.querySelectorAll("[data-clip-row]"));
  if (rows.length !== baseline.length) return false;
  const close = (actual, expected) => {
    const number = Number(expected);
    return Number.isFinite(actual) && Number.isFinite(number) && Math.abs(actual - number) < 0.0011;
  };
  return baseline.every((item, index) => {
    if (!item || item.index !== index) return false;
    const row = rows[index];
    const keep = row.querySelector('[data-field="keep"]')?.checked !== false;
    const start = parseClipTime(row.querySelector('[data-field="start"]')?.value);
    const end = parseClipTime(row.querySelector('[data-field="end"]')?.value);
    return item.keep === keep && close(start, item.start) && close(end, item.end);
  });
}

function renderAiCutDraftResult(root, proposal) {
  const box = root.querySelector("#ai-cut-draft-result");
  if (!box) return;
  if (!Array.isArray(proposal?.suggestions) || proposal.insufficient_evidence) {
    box.innerHTML = `<p class="muted">${escapeHtml(t("job.ai_cut_draft_no_evidence"))}</p>`;
    return;
  }
  const suggestions = proposal.suggestions;
  const counts = t("job.ai_cut_draft_counts")
    .replace("{candidates}", String(proposal.candidate_count ?? 0))
    .replace("{suggestions}", String(suggestions.length))
    .replace("{remaining}", String(proposal.remaining_count ?? 0));
  const items = suggestions.length
    ? `<ul>${suggestions.map((item) => `<li>#${Number(item.index) + 1} (${formatTime(item.start)}–${formatTime(item.end)}): ${escapeHtml(item.reason || "")}</li>`).join("")}</ul>`
    : `<p class="muted">${escapeHtml(t("job.ai_cut_draft_no_suggestions"))}</p>`;
  box.innerHTML = `<p class="muted">${escapeHtml(counts)}</p>${items}`;
}

export function setClipMessage(message, isError = false) {
  const box = document.getElementById("clip-editor-message");
  if (!box) return;
  box.innerHTML = `<div class="${isError ? "error" : "notice"}">${message}</div>`;
}
export const collectEditedClipsForTest = collectEditedClips;
