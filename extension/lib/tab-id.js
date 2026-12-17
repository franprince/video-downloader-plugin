// Tab ID and incognito context validation shared by popup and service worker.

export async function validateTabId(tabId, { getTab, inIncognitoContext } = {}) {
  if (!Number.isInteger(tabId) || tabId < 0 || typeof getTab !== "function") {
    return false;
  }
  try {
    const tab = await getTab(tabId);
    if (!tab || tab.id !== tabId) return false;
    if (
      typeof inIncognitoContext === "boolean" &&
      typeof tab.incognito === "boolean" &&
      tab.incognito !== inIncognitoContext
    ) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
}
