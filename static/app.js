(() => {
  'use strict';

  // --- Accessible post-interaction validation & ARIA sync ---
  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute('aria-describedby') || '')
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute('aria-describedby', ids.join(' '));
    else el.removeAttribute('aria-describedby');
  };

  const announcer = document.createElement('div');
  announcer.setAttribute('aria-live', 'polite');
  announcer.classList.add('visually-hidden');
  document.body.append(announcer);

  let announceTimer;
  let announcedField;
  const flagged = new WeakSet();
  const announced = new WeakSet();
  const supportsUserInvalid = CSS.supports('selector(:user-invalid)');
  const dirtyState = new WeakMap();

  const announceError = (el) => {
    const errorEl = el.dataset.error ? document.getElementById(el.dataset.error) : null;
    if (!errorEl) return;
    const labelText = el.labels?.[0] ? `${el.labels[0].textContent.trim()}: ` : '';
    clearTimeout(announceTimer);
    announcer.textContent = '';
    announcedField = el;
    announceTimer = setTimeout(() => {
      announcer.textContent = labelText + errorEl.textContent.replace(/\s+/g, ' ').trim();
    }, 450);
  };

  const syncAria = (el, shouldAnnounce = false) => {
    if (!el.matches?.('input, select, textarea')) return;
    const invalid = supportsUserInvalid
      ? el.matches(':user-invalid')
      : el.classList.contains('user-invalid-fallback');

    if (invalid) {
      if (shouldAnnounce && !announced.has(el)) {
        announceError(el);
        announced.add(el);
      }
      el.setAttribute('aria-invalid', 'true');
      linkError(el, true);
      flagged.add(el);
    } else if (flagged.has(el) || el.getAttribute('aria-invalid') !== 'true') {
      el.setAttribute('aria-invalid', 'false');
      linkError(el, false);
      flagged.delete(el);
      announced.delete(el);
      if (announcedField === el) {
        clearTimeout(announceTimer);
        announcer.textContent = '';
      }
    }
  };

  document.querySelectorAll('form[data-validate-form]').forEach((form) => {
    form.querySelectorAll('input, select, textarea').forEach((el) => {
      if (!el.hasAttribute('aria-invalid')) el.setAttribute('aria-invalid', 'false');
    });

    if (!supportsUserInvalid) {
      const updateFallback = (el) => {
        const valid = el.validity.valid;
        el.classList.toggle('user-invalid-fallback', !valid);
      };
      form.addEventListener('input', (e) => {
        const el = e.target;
        if (!el.checkValidity) return;
        const state = dirtyState.get(el) || { interacted: false, blurred: false };
        state.interacted = true;
        dirtyState.set(el, state);
        if (state.blurred) updateFallback(el);
      });
      form.addEventListener('blur', (e) => {
        const el = e.target;
        if (!el.checkValidity) return;
        const state = dirtyState.get(el) || { interacted: false, blurred: false };
        state.blurred = true;
        dirtyState.set(el, state);
        if (state.interacted) updateFallback(el);
      }, true);
      form.addEventListener('invalid', (e) => {
        const el = e.target;
        dirtyState.set(el, { interacted: true, blurred: true });
        updateFallback(el);
      }, true);
    }

    form.addEventListener('blur', (e) => syncAria(e.target, true), true);
    form.addEventListener('input', (e) => {
      if (e.target.hasAttribute?.('aria-invalid')) syncAria(e.target);
    });
    form.addEventListener('invalid', (e) => {
      announced.add(e.target);
      syncAria(e.target);
    }, true);
    form.addEventListener('reset', () => {
      setTimeout(() => {
        [...form.elements].forEach((el) => {
          if (!el.matches?.('input, select, textarea')) return;
          dirtyState.delete(el);
          el.classList.remove('user-invalid-fallback');
          flagged.delete(el);
          announced.delete(el);
          el.setAttribute('aria-invalid', 'false');
          linkError(el, false);
        });
      }, 0);
    });
  });

  // --- Password visibility toggle ---
  document.querySelectorAll('[data-password-toggle]').forEach((button) => {
    button.addEventListener('click', () => {
      const input = document.getElementById(button.dataset.passwordToggle);
      if (!input) return;
      const showing = input.type === 'text';
      input.type = showing ? 'password' : 'text';
      button.setAttribute('aria-pressed', showing ? 'false' : 'true');
      button.setAttribute('aria-label', showing ? '显示密码' : '隐藏密码');
      button.textContent = showing ? '显示' : '隐藏';
    });
  });

  // --- Smart single-link paste extraction ---
  const shareInput = document.getElementById('share-input');
  const passwordInput = document.getElementById('share-password');
  if (shareInput && passwordInput) {
    shareInput.addEventListener('paste', () => {
      setTimeout(() => {
        const text = shareInput.value;
        const urlMatches = text.match(/https?:\/\/(?:pan|yun)\.baidu\.com\/[^\s]+/gi) || [];
        if (urlMatches.length !== 1 || passwordInput.value.trim()) return;

        const queryPwd = text.match(/[?&]pwd=([0-9A-Za-z]{4})/i);
        const inlinePwd = text.match(/(?:提取码|密码|pwd|code)(?:\s*(?:code|pwd))?\s*[:：=]?\s*([0-9A-Za-z]{4})\b/i);
        const found = queryPwd?.[1] || inlinePwd?.[1];
        if (found) {
          passwordInput.value = found;
        }
      }, 0);
    });
  }

  // --- Transfer form AJAX submission & live task polling ---
  const transferForm = document.getElementById('transfer-form');
  const submitBtn = document.getElementById('submit-transfer-btn');
  const feedbackEl = document.getElementById('form-feedback');
  const redirectBanner = document.getElementById('redirect-banner');
  const tasksContainer = document.getElementById('tasks-container');
  const tasksTbody = document.getElementById('tasks-tbody');
  const refreshBtn = document.getElementById('refresh-tasks-btn');

  const statusLabel = {
    pending: '排队中',
    running: '执行中',
    success: '成功',
    failed: '失败',
  };

  let pollTimer = null;
  let redirectTimer = null;
  let pendingBatch = null;

  const clearRedirectCountdown = (hideBanner = false) => {
    if (redirectTimer !== null) {
      clearInterval(redirectTimer);
      redirectTimer = null;
    }
    if (hideBanner && redirectBanner) {
      redirectBanner.hidden = true;
      redirectBanner.replaceChildren();
    }
  };

  const showRedirectCountdown = (targetUrl, delaySeconds) => {
    if (!targetUrl) return;
    clearRedirectCountdown(true);

    if (delaySeconds <= 0) {
      window.location.assign(targetUrl);
      return;
    }

    if (!redirectBanner) {
      window.location.assign(targetUrl);
      return;
    }

    let remaining = delaySeconds;
    const textSpan = document.createElement('span');
    textSpan.className = 'redirect-banner-text';
    textSpan.textContent = `转存成功！${remaining} 秒后自动跳转至共享目录...`;

    const actions = document.createElement('div');
    actions.className = 'redirect-banner-actions';

    const goNowLink = document.createElement('a');
    goNowLink.className = 'btn-primary';
    goNowLink.href = targetUrl;
    goNowLink.rel = 'noopener noreferrer';
    goNowLink.textContent = '立即跳转 ↗';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn-secondary';
    cancelBtn.textContent = '取消自动跳转';
    cancelBtn.addEventListener('click', () => {
      clearRedirectCountdown(false);
      textSpan.textContent = '已取消自动跳转，可随时点击右侧按钮前往查看。';
      cancelBtn.remove();
    });

    actions.append(goNowLink, cancelBtn);
    redirectBanner.replaceChildren(textSpan, actions);
    redirectBanner.hidden = false;

    redirectTimer = setInterval(() => {
      remaining -= 1;
      if (remaining <= 0) {
        clearRedirectCountdown(false);
        textSpan.textContent = '正在跳转...';
        window.location.assign(targetUrl);
      } else {
        textSpan.textContent = `转存成功！${remaining} 秒后自动跳转至共享目录...`;
      }
    }, 1000);
  };

  const setFeedback = (text, tone = 'info') => {
    if (!feedbackEl) return;
    if (!text) {
      feedbackEl.hidden = true;
      feedbackEl.replaceChildren();
      return;
    }
    feedbackEl.className = `alert form-feedback alert-${tone}`;
    const badge = document.createElement('span');
    badge.className = 'alert-badge';
    badge.setAttribute('aria-hidden', 'true');
    badge.textContent = tone === 'success' ? '✓' : tone === 'error' ? '!' : '…';
    const msg = document.createElement('span');
    msg.textContent = text;
    feedbackEl.replaceChildren(badge, msg);
    feedbackEl.hidden = false;
  };

  const buildTaskRow = (task) => {
    const tr = document.createElement('tr');

    const thId = document.createElement('th');
    thId.scope = 'row';
    const code = document.createElement('code');
    code.textContent = task.id;
    thId.append(code);

    const tdStatus = document.createElement('td');
    const pill = document.createElement('span');
    pill.className = `pill pill-${task.status}`;
    pill.textContent = statusLabel[task.status] || task.status;
    tdStatus.append(pill);

    const tdLink = document.createElement('td');
    const urlDiv = document.createElement('div');
    urlDiv.className = 'cell-url';
    urlDiv.textContent = task.share_link;
    const pathDiv = document.createElement('div');
    pathDiv.className = 'muted small';
    pathDiv.textContent = `目标：${task.save_path}`;
    tdLink.append(urlDiv, pathDiv);

    const tdDetail = document.createElement('td');
    const summaryDiv = document.createElement('div');
    if (task.error) {
      summaryDiv.className = 'text-error';
      summaryDiv.textContent = task.error;
    } else if (Array.isArray(task.files) && task.files.length > 0) {
      summaryDiv.textContent = `已转存 ${task.files.length} 项：${task.files.join(', ')}`;
    } else {
      summaryDiv.textContent = task.step || '';
    }
    tdDetail.append(summaryDiv);

    const targetFolderUrl = task.folder_url || task.redirect_url;
    if (task.status === 'success' && targetFolderUrl) {
      const linkWrap = document.createElement('div');
      const link = document.createElement('a');
      link.className = 'task-redirect-link small';
      link.href = targetFolderUrl;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = `打开存储目录（${task.save_path}）↗`;
      linkWrap.append(link);
      tdDetail.append(linkWrap);
    }

    if (Array.isArray(task.renamed_files) && task.renamed_files.length > 0) {
      const renameDiv = document.createElement('div');
      renameDiv.className = 'muted small';
      renameDiv.textContent = `重命名：${task.renamed_files.map(([oldP, newN]) => `${oldP} → ${newN}`).join('；')}`;
      tdDetail.append(renameDiv);
    }

    if (Array.isArray(task.logs) && task.logs.length > 0) {
      const details = document.createElement('details');
      details.className = 'log-details';
      const summary = document.createElement('summary');
      summary.textContent = `执行日志（${task.logs.length} 条）`;
      const ul = document.createElement('ul');
      ul.className = 'log-list';
      task.logs.forEach((line) => {
        const li = document.createElement('li');
        li.textContent = line;
        ul.append(li);
      });
      details.append(summary, ul);
      tdDetail.append(details);
    }

    const tdTime = document.createElement('td');
    tdTime.textContent = task.created_at || '-';

    tr.append(thId, tdStatus, tdLink, tdDetail, tdTime);
    return tr;
  };

  const renderTasks = (tasks) => {
    if (!tasksTbody) return;
    tasksTbody.replaceChildren();
    if (!tasks || tasks.length === 0) {
      const tr = document.createElement('tr');
      tr.className = 'empty-row';
      const td = document.createElement('td');
      td.colSpan = 5;
      td.className = 'muted';
      td.textContent = '暂无转存任务，提交上方表单即可在此实时查看结果。';
      tr.append(td);
      tasksTbody.append(tr);
      return;
    }

    tasks.forEach((task) => {
      tasksTbody.append(buildTaskRow(task));
    });
  };

  const hasActiveRows = () =>
    Boolean(tasksTbody && tasksTbody.querySelector('.pill-pending, .pill-running'));

  const retryPollLater = (status) => {
    clearTimeout(pollTimer);
    // 401/403 mean the session is gone; retrying would never succeed
    if (status === 401 || status === 403) return;
    if (pendingBatch || hasActiveRows()) {
      pollTimer = setTimeout(fetchTasks, 3000);
    }
  };

  const fetchTasks = async () => {
    if (!tasksContainer) return;
    const url = tasksContainer.dataset.tasksUrl;
    if (!url) return;

    try {
      const res = await fetch(url, { headers: { Accept: 'application/json' } });
      if (!res.ok) {
        retryPollLater(res.status);
        return;
      }
      const data = await res.json();
      const tasks = data.tasks || [];
      renderTasks(tasks);

      if (pendingBatch) {
        const batchTasks = tasks.filter((t) => pendingBatch.ids.has(t.id));
        const allFinished =
          batchTasks.length === pendingBatch.ids.size &&
          batchTasks.every((t) => t.status === 'success' || t.status === 'failed');

        if (allFinished) {
          const completedBatch = pendingBatch;
          pendingBatch = null;
          const allSucceeded = batchTasks.every((t) => t.status === 'success');
          if (allSucceeded) {
            setFeedback(`转存成功！共完成 ${batchTasks.length} 个任务，结果已更新在下方列表中。`, 'success');
            if (completedBatch.redirectUrl) {
              showRedirectCountdown(completedBatch.redirectUrl, completedBatch.delay);
            }
          } else {
            clearRedirectCountdown(true);
            setFeedback('部分或全部转存任务失败，请查看下方错误详情。', 'error');
          }
        }
      }

      const hasActive = tasks.some((t) => t.status === 'pending' || t.status === 'running');
      clearTimeout(pollTimer);
      if (hasActive) {
        pollTimer = setTimeout(fetchTasks, 1500);
      }
    } catch {
      // Transient polling error: keep polling while work is still outstanding
      retryPollLater(0);
    }
  };

  if (refreshBtn) {
    refreshBtn.addEventListener('click', () => {
      fetchTasks();
    });
  }

  if (transferForm && submitBtn) {
    transferForm.addEventListener('submit', async (event) => {
      if (!transferForm.checkValidity()) {
        const firstInvalid = transferForm.querySelector(':invalid');
        if (firstInvalid) firstInvalid.focus();
        return;
      }

      const apiUrl = transferForm.dataset.apiUrl;
      if (!apiUrl) return;

      event.preventDefault();
      submitBtn.disabled = true;
      clearRedirectCountdown(true);
      pendingBatch = null;
      setFeedback('正在提交转存任务...', 'info');

      try {
        const formData = new FormData(transferForm);
        const payload = {
          share_input: formData.get('share_input') || '',
          password: formData.get('password') || '',
          rename_list: formData.get('rename_list') || '',
        };

        const res = await fetch(apiUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRF-Token': transferForm.dataset.csrfToken || '',
            Accept: 'application/json',
          },
          body: JSON.stringify(payload),
        });

        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          setFeedback(data.error || `提交失败（HTTP ${res.status}）`, 'error');
          return;
        }

        const submittedTasks = Array.isArray(data.tasks) ? data.tasks : [];
        const count = submittedTasks.length || 1;
        if (submittedTasks.length > 0) {
          pendingBatch = {
            ids: new Set(submittedTasks.map((t) => t.id)),
            redirectUrl: data.redirect_url || '',
            delay: Number.isFinite(Number(data.redirect_delay)) ? Number(data.redirect_delay) : 3,
          };
        }

        // Reset form cleanly so :user-invalid does not trigger on emptied required fields
        if (shareInput) shareInput.defaultValue = '';
        if (passwordInput) passwordInput.defaultValue = '';
        const renameInput = document.getElementById('rename-list');
        if (renameInput) renameInput.defaultValue = '';
        transferForm.reset();

        setFeedback(`已提交 ${count} 个转存任务，正在后台执行，请查看下方实时进度...`, 'success');
        await fetchTasks();
      } catch {
        setFeedback('网络异常，无法连接到服务端，请稍后重试。', 'error');
      } finally {
        submitBtn.disabled = false;
      }
    });

    // Resume polling on load if any server-rendered task is active
    fetchTasks();
  }
})();
