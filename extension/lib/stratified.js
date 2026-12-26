(function (root) {
  "use strict";

  const { decodeGzipSearchId } = root.FloorWatchDomains;
  const { postTradeSearchQuery } = root.FloorWatchSearchClient;
  const bootstrapper = root.FloorWatchBootstrapper;

  async function buildStratifiedIds(meta, sampleMode, maxItems, seedPriceResult) {
    if (!meta || sampleMode === "page" || !bootstrapper) {
      return null;
    }
    const rawQueryId = (meta.urlSearchId && meta.urlSearchId.startsWith("H4sI")) ? meta.urlSearchId : meta.searchId;
    const decodedQuery = await decodeGzipSearchId(rawQueryId);
    if (!decodedQuery) {
      return null;
    }

    const slices = [];
    const baseSpec =
      sampleMode === "stratified"
        ? [
            { name: "price_asc", query: decodedQuery, sort: { price: "asc" }, share: 0.35 },
            { name: "newest", query: decodedQuery, sort: { indexed: "desc" }, share: 0.35 },
          ]
        : [
            { name: "price_asc", query: decodedQuery, sort: { price: "asc" }, share: 0.5 },
            { name: "newest", query: decodedQuery, sort: { indexed: "desc" }, share: 0.5 },
          ];

    if (sampleMode === "stratified") {
      const existingCorr =
        decodedQuery.filters &&
        decodedQuery.filters.misc_filters &&
        decodedQuery.filters.misc_filters.filters &&
        decodedQuery.filters.misc_filters.filters.corrupted;
      if (!existingCorr) {
        const corrQuery = JSON.parse(JSON.stringify(decodedQuery));
        corrQuery.filters = corrQuery.filters && typeof corrQuery.filters === "object" ? corrQuery.filters : {};
        corrQuery.filters.misc_filters = corrQuery.filters.misc_filters && typeof corrQuery.filters.misc_filters === "object" ? corrQuery.filters.misc_filters : {};
        corrQuery.filters.misc_filters.filters = corrQuery.filters.misc_filters.filters && typeof corrQuery.filters.misc_filters.filters === "object" ? corrQuery.filters.misc_filters.filters : {};
        corrQuery.filters.misc_filters.filters.corrupted = { option: "true" };
        baseSpec.push({ name: "corrupted_newest", query: corrQuery, sort: { indexed: "desc" }, share: 0.3 });
      }
    }

    let basePriceResult = seedPriceResult || null;
    let winningCand = basePriceResult && basePriceResult.searchEndpointUrl
      ? { origin: basePriceResult.origin, apiPrefix: basePriceResult.apiPrefix, url: basePriceResult.searchEndpointUrl }
      : null;

    for (let i = 0; i < baseSpec.length; i += 1) {
      const spec = baseSpec[i];
      let res = null;
      if (spec.name === "price_asc" && seedPriceResult && seedPriceResult.resultIds && seedPriceResult.resultIds.length > 0) {
        res = seedPriceResult;
      } else {
        if (i > 0 || basePriceResult) {
          await new Promise((resolve) => setTimeout(resolve, 1500));
        }
        res = await postTradeSearchQuery(meta, spec.query, spec.sort, winningCand);
      }
      if (res && res.resultIds.length > 0) {
        if (!winningCand && res.searchEndpointUrl) {
          winningCand = { origin: res.origin, apiPrefix: res.apiPrefix, url: res.searchEndpointUrl };
        }
        slices.push({
          queryId: res.searchId || meta.searchId,
          ids: res.resultIds,
          share: spec.share,
        });
        if (spec.name === "price_asc") {
          basePriceResult = res;
        }
      }
    }

    if (slices.length === 0) {
      return null;
    }
    const fetchEntries =
      typeof bootstrapper.mergeStratifiedEntries === "function"
        ? bootstrapper.mergeStratifiedEntries(slices, maxItems)
        : bootstrapper.mergeStratifiedSlices(slices, maxItems).map((id) => ({ id, queryId: meta.searchId }));
    if (fetchEntries.length === 0) {
      return null;
    }
    const winner = basePriceResult || winningCand || null;
    return {
      fetchEntries,
      resultIds: fetchEntries.map((entry) => entry.id),
      allResultIds: basePriceResult ? basePriceResult.resultIds : [],
      resultTotal: basePriceResult && typeof basePriceResult.total === "number" ? basePriceResult.total : null,
      searchId: basePriceResult && basePriceResult.searchId ? basePriceResult.searchId : meta.searchId,
      origin: (winner && winner.origin) || meta.origin,
      apiPrefix: (winner && winner.apiPrefix) || meta.apiPrefix,
      searchEndpointUrl: (winner && (winner.searchEndpointUrl || winner.url)) || meta.searchEndpointUrl || "",
    };
  }

  const api = {
    buildStratifiedIds,
  };

  root.FloorWatchStratified = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
