// Tracks active tabs across browser windows and notifies subscribers on promote/demote transitions.

export function createActiveTabTracker({ queryTabs = null } = {}) {
  const activeByWindow = new Map(); // windowId -> tabId
  const subscribers = new Set(); // Set<{ onPromote?, onDemote? }>

  function notifyPromote(tabId) {
    for (const subscriber of subscribers) {
      subscriber.onPromote?.(tabId);
    }
  }

  function notifyDemote(tabId) {
    for (const subscriber of subscribers) {
      subscriber.onDemote?.(tabId);
    }
  }

  function isActiveTab(tabId) {
    for (const activeTabId of activeByWindow.values()) {
      if (activeTabId === tabId) return true;
    }
    return false;
  }

  function subscribe(subscriber = {}) {
    subscribers.add(subscriber);
    if (subscriber.onPromote) {
      for (const tabId of new Set(activeByWindow.values())) {
        subscriber.onPromote(tabId);
      }
    }
    return () => {
      subscribers.delete(subscriber);
    };
  }

  function onTabActivated({ tabId, windowId = 0 }) {
    const prevTabId = activeByWindow.get(windowId);
    if (prevTabId !== undefined && prevTabId !== tabId) {
      activeByWindow.set(windowId, tabId);
      if (!isActiveTab(prevTabId)) {
        notifyDemote(prevTabId);
      }
    } else {
      activeByWindow.set(windowId, tabId);
    }
    notifyPromote(tabId);
  }

  function onTabRemoved(tabId) {
    let wasActive = false;
    for (const [windowId, activeTabId] of activeByWindow) {
      if (activeTabId === tabId) {
        activeByWindow.delete(windowId);
        wasActive = true;
      }
    }
    if (wasActive) {
      notifyDemote(tabId);
    }
  }

  function onTabReplaced(addedTabId, removedTabId) {
    if (removedTabId == null || removedTabId === addedTabId) return;
    const hasValidAddedTab = typeof addedTabId === "number" && Number.isFinite(addedTabId) && addedTabId >= 0;
    let wasActive = false;
    for (const [windowId, activeTabId] of activeByWindow) {
      if (activeTabId === removedTabId) {
        if (hasValidAddedTab) {
          activeByWindow.set(windowId, addedTabId);
        } else {
          activeByWindow.delete(windowId);
        }
        wasActive = true;
      }
    }
    if (wasActive) {
      notifyDemote(removedTabId);
      if (hasValidAddedTab) {
        notifyPromote(addedTabId);
      }
    }
  }

  function replaceActiveTabs(tabs = []) {
    const prevActive = new Set(activeByWindow.values());
    activeByWindow.clear();
    for (const tab of tabs) {
      if (tab && typeof tab.id === "number" && tab.id >= 0) {
        activeByWindow.set(tab.windowId ?? 0, tab.id);
      }
    }
    const nextActive = new Set(activeByWindow.values());
    for (const tabId of prevActive) {
      if (!nextActive.has(tabId)) notifyDemote(tabId);
    }
    for (const tabId of nextActive) {
      notifyPromote(tabId);
    }
  }

  async function syncActiveTabs() {
    if (!queryTabs) return;
    const activeTabs = await queryTabs({ active: true });
    replaceActiveTabs(activeTabs);
  }

  return {
    isActiveTab,
    subscribe,
    onTabActivated,
    onTabRemoved,
    onTabReplaced,
    replaceActiveTabs,
    syncActiveTabs,
  };
}
