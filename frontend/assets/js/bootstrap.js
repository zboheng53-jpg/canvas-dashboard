/* Dashboard: bootstrap.js; loaded in index.html order. */
    // ---- Init ----
    // Demo mode: prevent fetches from clearing the static sample data
    const isDemoMode = !window.__OPEN_DESIGN_PREVIEW__ && (window.location.protocol === 'file:' || window.location.hostname === '');

    updateGreeting(new Date());
    initializeWeatherCampus();

    function initLegacyDashboard() {
      initClock();
      if (typeof loadProjectOverview === 'function') loadProjectOverview();
      if (typeof fetchProjectTodos === 'function') fetchProjectTodos();
      loadTodaySchedule();
      loadTodoSourcePreferences();
      fetchWeather();
      fetchTerm();
      fetchCanvasTodos();
      if (typeof fetchCustomTags === 'function') fetchCustomTags();
      fetchCustomTodos();
      fetchHaokeTodos();
      fetchZhixuemengTodos();
      fetchZhihuishuTodos();
      fetchKetangpaiTodos();
      fetchTongjiojTodos();
      refreshSessionActivity();
    }

    function needsBackgroundRefresh(result) {
      if (!result || result.need_setup) return false;
      if (['disconnected', 'needs_reauth'].includes(result.sync?.connection_state)) return false;
      if (result.sync?.refreshing) return false;
      return Boolean(result.stale || result.has_cache === false);
    }

    async function initFromBootstrap() {
      const platformKeys = ['canvas', 'haoke', 'zhixuemeng', 'zhihuishu', 'ketangpai', 'tongjioj'];
      const finishes = typeof beginPlatformRequest === 'function'
        ? platformKeys.map((p) => beginPlatformRequest(p))
        : [];
      let succeeded = false;
      let stalePlatforms = [];
      let bootTjojToken = null;
      window.__bootstrapInFlight = true;
      window.__bootstrapDone = false;
      if (typeof tongjiojPending !== 'undefined' && tongjiojPending === null) {
        bootTjojToken = { courseId: '', promise: null, force: false, bootstrap: true };
        tongjiojPending = bootTjojToken;
      }
      try {
        const campus = typeof selectedWeatherCampus === 'function' ? selectedWeatherCampus() : 'siping';
        const resp = await fetch(`/api/bootstrap?campus=${encodeURIComponent(campus)}&view=overview`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (!data || !data.ok) throw new Error('Invalid bootstrap payload');

        if (data.today_shanghai) {
          window.customToday = data.today_shanghai;
        }
        if (data.clock && typeof applyClockPayload === 'function') {
          applyClockPayload(data.clock);
        }
        if (data.term && typeof applyTermPayload === 'function') {
          applyTermPayload(data.term);
        }
        if (data.weather && typeof applyWeatherPayload === 'function') {
          applyWeatherPayload(data.weather);
        }
        if (data.preferences && typeof applyTodoSourcePreferences === 'function') {
          applyTodoSourcePreferences(data.preferences, { deferRender: true });
        }
        if (Array.isArray(data.tags) && typeof applyCustomTags === 'function') {
          applyCustomTags(data.tags, { deferRender: true });
        }
        if (data.projects && typeof applyProjectBootstrap === 'function') {
          applyProjectBootstrap(data.projects);
        }
        if (data.agenda && typeof applyForwardAgenda === 'function') {
          applyForwardAgenda(data.agenda);
        }
        if (data.custom_todos && typeof applyCustomTodos === 'function') {
          applyCustomTodos(data.custom_todos, { deferRender: true });
        }

        const platforms = data.platforms || {};
        if (data.sync_credibility && typeof applySyncCredibility === 'function') {
          applySyncCredibility(data.sync_credibility);
        }
        if (platforms.canvas && typeof applyCanvasTodos === 'function') {
          applyCanvasTodos(platforms.canvas, { deferRender: true });
          if (needsBackgroundRefresh(platforms.canvas)) stalePlatforms.push('canvas');
        }
        if (platforms.haoke && typeof applyHaokeTodos === 'function') {
          applyHaokeTodos(platforms.haoke, { deferRender: true });
          if (needsBackgroundRefresh(platforms.haoke)) stalePlatforms.push('haoke');
        }
        if (platforms.zhixuemeng && typeof applyZhixuemengTodos === 'function') {
          applyZhixuemengTodos(platforms.zhixuemeng, { deferRender: true });
          if (needsBackgroundRefresh(platforms.zhixuemeng)) stalePlatforms.push('zhixuemeng');
        }
        if (platforms.zhihuishu && typeof applyZhihuishuTodos === 'function') {
          applyZhihuishuTodos(platforms.zhihuishu, { deferRender: true });
        }
        if (platforms.ketangpai && typeof applyKetangpaiTodos === 'function') {
          applyKetangpaiTodos(platforms.ketangpai, '', { deferRender: true });
          if (needsBackgroundRefresh(platforms.ketangpai)) stalePlatforms.push('ketangpai');
        }
        if (platforms.tongjioj && typeof applyTongjiojTodos === 'function') {
          const tjoj = platforms.tongjioj;
          const tjojStale = tjoj.ok && needsBackgroundRefresh(tjoj);
          if (tjojStale) {
            applyTongjiojTodos(
              { ...tjoj, sync: { ...(tjoj.sync || {}), refreshing: true } },
              { deferRender: true },
            );
            stalePlatforms.push('tongjioj');
          } else {
            applyTongjiojTodos(tjoj, { deferRender: true });
            if (tjoj.sync?.refreshing && typeof scheduleTongjiojPoll === 'function') {
              scheduleTongjiojPoll('', tongjiojLoadVersion, tjoj);
            }
          }
        }

        if (typeof applyReauthPlatforms === 'function') {
          applyReauthPlatforms(data.reauth_platforms);
        }

        if (typeof markSessionActivityRefreshed === 'function') {
          markSessionActivityRefreshed();
        }
        window.academicChanges?.apply(data.academic_changes);
        if (typeof renderUnifiedList === 'function') {
          renderUnifiedList({ immediate: true });
        }
        if (typeof renderDashboardSyncStatus === 'function') {
          renderDashboardSyncStatus();
        }
        if (typeof updateAttentionStatus === 'function') {
          updateAttentionStatus();
        }
        succeeded = true;
      } catch (err) {
        console.warn('Bootstrap load failed, falling back to individual requests:', err);
      } finally {
        window.__bootstrapInFlight = false;
        window.__bootstrapDone = true;
        if (bootTjojToken && typeof tongjiojPending !== 'undefined' && tongjiojPending === bootTjojToken) {
          tongjiojPending = null;
        }
        for (const finish of finishes) {
          try { finish(); } catch (_) {}
        }
      }

      if (!succeeded) {
        initLegacyDashboard();
        window.academicChanges?.refresh();
        return;
      }

      for (const platform of stalePlatforms) {
        if (platform === 'canvas') fetchCanvasTodos(false, false);
        else if (platform === 'haoke') fetchHaokeTodos(false, false);
        else if (platform === 'zhixuemeng') fetchZhixuemengTodos(false, false);
        else if (platform === 'ketangpai') fetchKetangpaiTodos('', false, false);
        else if (platform === 'tongjioj' && typeof triggerTongjiojBackgroundRefresh === 'function') {
          triggerTongjiojBackgroundRefresh('');
        }
      }
    }

    if (!isDemoMode) {
      if (typeof beginBootRenderCoalesce === 'function') beginBootRenderCoalesce(240);
      if (window.__OPEN_DESIGN_PREVIEW__) {
        tickClock();
        initLegacyDashboard();
      } else {
        initFromBootstrap();
        tickClock();
      }
    } else {
      tickClock();
      window.customToday = '2026-07-25';
      const updatedEl = document.getElementById('list-updated');
      if (updatedEl) updatedEl.textContent = '';

      canvasItems = [
        { id: 1, title: '《自动控制原理》第七章课后练习提交', course: '自动控制原理', type: '作业', due_str: '2026-07-25', due_ts: '2026-07-25T23:59:00', url: '' },
        { id: 2, title: '《自动控制原理》课件整理与重排版', course: '自动控制原理', type: '课件', due_str: '—', due_ts: null, url: '' },
      ];
      highlightedIds = [];
      hiddenIds = [];
      canvasDeletedIds = [];

      haokeItems = [
        { id: 1, title: '线性代数 第六次直播课签到与随堂练习', course: '线性代数', type: '直播', due_str: '2026-07-23', due_ts: '2026-07-23T20:00:00', url: '' },
      ];
      haokeHighlightedIds = [1];
      haokeHiddenIds = [];
      haokeDeletedIds = [];

      zhixuemengItems = [
        { id: 1, title: '《工程伦理》阶段测试（客观题 40 道）', course: '工程伦理', type: '测验', due_str: '2026-07-27', due_ts: '2026-07-27T23:59:00', url: '' },
      ];
      zhixuemengHighlightedIds = [];
      zhixuemengHiddenIds = [];
      zhixuemengDeletedIds = [];

      zhihuishuItems = [
        { id: 1, title: '《大学物理》第三章作业（光学部分）', course: '大学物理', type: '作业', due_str: '2026-07-26', due_ts: '2026-07-26T23:59:00', url: '' },
      ];
      zhihuishuHighlightedIds = [];
      zhihuishuHiddenIds = [];
      zhihuishuDeletedIds = [];

      ketangpaiItems = [
        { id: 1, title: '1.力的基本概念，力系简化（1）', course: '力学原理A', type: '作业', due_str: '2026-09-22', due_ts: '2026-09-22T23:59:00', url: '' },
      ];
      ketangpaiHighlightedIds = [];
      ketangpaiHiddenIds = [];
      ketangpaiDeletedIds = [];

      tongjiojItems = [
        { id: 'tjoj_590', title: 'HW1线性表', course: '2026秋数据结构与算法设计（刘春梅）', type: '编程作业', due_str: '2026-10-08 23:59', due_ts: '2026-10-08T23:59:59+08:00', url: 'https://oj.tongji.edu.cn/index.php/assignments#1' },
      ];
      tongjiojHighlightedIds = [];
      tongjiojHiddenIds = [];
      tongjiojDeletedIds = [];

      projectItems = [
        { id: 101, project_id: 1, task_id: 11, kind: 'task', title: '全国大学生数学建模竞赛 · 选题与组内分工', project_name: '数学建模竞赛', due_date: '2026-07-27', flagged: false },
      ];

      customItems = [
        { id: 2001, text: '实验室周报提交', due_date: '2026-07-25', labels: ['实验室'], highlighted: false, done: false, subtasks: [] },
        { id: 2002, text: '整理自动化专业笔记归档', due_date: null, labels: ['学习笔记', '归档'], highlighted: false, done: false, subtasks: [] },
      ];

      // Pin the demo clock so tickClock() does not retry /api/clock every second
      serverTime = new Date('2026-07-25T15:19:42').getTime();
      clockStart = Date.now();

      renderUnifiedList();
    }

    const scheduledBackgroundTasks = [];
    function scheduleVisibilityTask(name, fn, intervalMs) {
      scheduledBackgroundTasks.push({
        name,
        fn,
        intervalMs,
        lastRunAt: Date.now(),
      });
    }

    function checkAndRunScheduledTasks() {
      if (document.visibilityState === 'hidden') return;
      const now = Date.now();
      for (const task of scheduledBackgroundTasks) {
        if (now - task.lastRunAt >= task.intervalMs) {
          task.lastRunAt = now;
          try { task.fn(); } catch (_) {}
        }
      }
    }

    if (!isDemoMode) {
      scheduleVisibilityTask('canvas', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('canvas')) fetchCanvasTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('haoke', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('haoke')) fetchHaokeTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('zhixuemeng', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('zhixuemeng')) fetchZhixuemengTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('zhihuishu', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('zhihuishu')) fetchZhihuishuTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('ketangpai', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('ketangpai')) fetchKetangpaiTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('tongjioj', () => { if (typeof isPlatformConfigured !== 'function' || isPlatformConfigured('tongjioj')) fetchTongjiojTodos(); }, 30 * 60 * 1000);
      scheduleVisibilityTask('term', fetchTerm, 60 * 1000);
      scheduleVisibilityTask('weather', fetchWeather, 60 * 60 * 1000);

      // Periodically check scheduled tasks every 10s (only runs work when tab is visible)
      setInterval(checkAndRunScheduledTasks, 10000);
    }


    // LINK-09: Cross-tab sync and cross-midnight date change detection
    let syncChannel = null;
    try {
      if (typeof BroadcastChannel !== 'undefined') {
        syncChannel = new BroadcastChannel('canvas_dashboard_sync');
        syncChannel.onmessage = (event) => {
          if (event?.data?.type === 'data_changed') {
            debounceRefreshAll();
          }
        };
      }
    } catch (_) {}

    function notifyCrossTabChange(source = 'general') {
      try {
        if (syncChannel) {
          syncChannel.postMessage({ type: 'data_changed', source, timestamp: Date.now() });
        }
        localStorage.setItem('cda_sync_signal', `${Date.now()}_${source}`);
      } catch (_) {}
    }
    window.notifyCrossTabChange = notifyCrossTabChange;

    window.addEventListener('storage', (e) => {
      if (e.key === 'cda_sync_signal' && e.newValue) {
        debounceRefreshAll();
      }
    });

    let debounceTimer = null;
    function debounceRefreshAll() {
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        if (typeof refreshWorkspaceSurfaces === 'function') {
          refreshWorkspaceSurfaces();
        } else {
          fetchCustomTodos();
          if (typeof fetchProjectTodos === 'function') fetchProjectTodos();
          if (typeof loadTodaySchedule === 'function') loadTodaySchedule();
        }
      }, 300);
    }

    let lastKnownShanghaiDay = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());

    function checkDateRollOver() {
      const currentShanghaiDay = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());
      if (currentShanghaiDay !== lastKnownShanghaiDay) {
        lastKnownShanghaiDay = currentShanghaiDay;
        window.customToday = currentShanghaiDay;
        if (typeof refreshWorkspaceSurfaces === 'function') {
          refreshWorkspaceSurfaces();
        }
      }
    }

    function handleVisibilityResume() {
      checkDateRollOver();
      checkAndRunScheduledTasks();
    }

    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        handleVisibilityResume();
      }
    });
    window.addEventListener('focus', handleVisibilityResume);
