// =====================================================================
// BECERRA INC — BUSINESS MOVING GROUP (BMG) SCRIPT (UPGRADED)
//
// MODULES:
//   1. Keyword & Search Term Cleanup (B2B enforced, Word-Boundary Protected)
//   2. Cross-Ad-Group Cannibalization
//   3. Conversion Tracking Audit (Weekly)
//   4. Competitor Brand Monitor (Weekly)
//   5. Budget Pacing Alerts
//
// SCHEDULE: Hourly via Google Ads Scripts
// =====================================================================

var CONFIG = {
  alertEmail: 'alex@vectorinstallations.com',
  campaignFilter: 'Business Moving Group',
  dryRun: false,
  dateRange: 'LAST_30_DAYS'
};

function main() {
  var dryTag = CONFIG.dryRun ? '[DRY RUN] ' : '';
  var now = new Date();
  var dayOfWeek = now.getDay();
  var dayOfMonth = now.getDate();
  var currentHour = now.getHours();
  var isWeeklyRun = dayOfWeek === 1 && currentHour === 12;
  var isMonthlyRun = dayOfMonth === 1 && currentHour === 12;

  Logger.log(dryTag + '=== BMG ADS SCRIPT (UPGRADED) ===');
  Logger.log('Date: ' + now.toLocaleDateString() + ' ' + now.toLocaleTimeString());

  var emailBody = '';
  var emailAlerts = 0;

  // ==================================================================
  // HELPERS
  // ==================================================================
  
  // Generous substring matching (good for positive B2B words to catch relocat, lease, etc.)
  function containsSubstring(text, substrings) {
    var lower = text.toLowerCase();
    for (var i = 0; i < substrings.length; i++) {
      if (lower.indexOf(substrings[i]) !== -1) return true;
    }
    return false;
  }

  // Bulletproof word-boundary matching (essential for negatives to prevent blocking "warehouse" due to "house")
  function containsExactWord(text, words) {
    var lower = text.toLowerCase();
    for (var i = 0; i < words.length; i++) {
      // \b enforces word boundaries, s? matches optional plural form
      var regex = new RegExp('\\b' + words[i] + 's?\\b', 'i');
      if (regex.test(lower)) return true;
    }
    return false;
  }

  function getExistingNegatives(entity) {
    var negatives = {};
    var iter = entity.negativeKeywords().get();
    while (iter.hasNext()) {
      negatives[iter.next().getText().toLowerCase()] = true;
    }
    return negatives;
  }

  // ==================================================================
  // B2B KEYWORD LISTS
  // ==================================================================
  
  // A search term MUST contain at least one of these to be considered B2B
  var B2B_REQUIRED = [
    'commercial', 'business', 'corporate', 'cubicle', 'cubicles',
    'office', 'warehouse', 'industrial', 'company', 'enterprise',
    'firm', 'organization', 'headquarters', 'hq', 'building',
    'suite', 'floor', 'tenant', 'lease', 'relocat'
  ];

  // Instant-block: obvious B2C residential audience
  // Upgraded with expanded residential keywords & word-boundary protection
  var BLOCK_ALWAYS = [
    'residential', 'house', 'home', 'apartment', 'condo', 'townhouse', 'townhome',
    'family', 'personal', 'studio apartment', 'bedroom', 'dorm', 'duplex', 'villa', 'estate',
    'sofa', 'couch', 'bed', 'mattress', 'refrigerator', 'fridge', 'washer', 'dryer', 'piano',
    'pool table', 'dresser', 'dining table', 'van', 'pickup', 'u-haul', 'uhaul', 'budget truck',
    'penske', '2 bedroom', '3 bedroom', '1 bedroom', 'self storage', 'storage unit', 'pod',
    'diy', 'tutorial', 'youtube', 'how to', 'reddit',
    'salary', 'job', 'hiring', 'career', 'glassdoor',
    'free', 'cheap', 'craigslist', 'man with a van', 'two men and a truck'
  ];

  // Vector territory — block from BMG to avoid overlap
  var VECTOR_OVERLAP = [
    'furniture', 'install', 'cubicle', 'partition', 'workstation',
    'desk', 'chair', 'panel', 'modular', 'disassembl', 'reassembl',
    'reconfigur', 'decommission', 'liquidat', 'surplus'
  ];

  var KW_RULES = {
    minClicks: 10,
    minImpressions: 200,
    minCtr: 0.02,
    maxCpc: 75.00,
    maxSpend: 150.00,
    maxPauses: 50,
    maxNegatives: 100
  };

  // ==================================================================
  // MODULE 1: KEYWORD & SEARCH TERM CLEANUP
  // ==================================================================
  (function bmgCleanup() {
    Logger.log('\n========== BMG KEYWORD CLEANUP ==========');

    var stats = { scanned: 0, paused: 0, negAdded: 0 };

    // --- KEYWORDS ---
    var kwIter = AdsApp.keywords()
      .withCondition("CampaignName CONTAINS_IGNORE_CASE '" + CONFIG.campaignFilter + "'")
      .withCondition("Status = ENABLED")
      .withCondition("AdGroupStatus = ENABLED")
      .withCondition("CampaignStatus = ENABLED")
      .forDateRange(CONFIG.dateRange)
      .get();

    while (kwIter.hasNext()) {
      var kw = kwIter.next();
      var kwStats = kw.getStatsFor(CONFIG.dateRange);
      var text = kw.getText().toLowerCase();
      var clicks = kwStats.getClicks();
      var conversions = kwStats.getConversions();
      var ctr = kwStats.getCtr();
      var impressions = kwStats.getImpressions();
      var avgCpc = kwStats.getAverageCpc();
      var cost = kwStats.getCost();

      stats.scanned++;
      if (conversions > 0) continue;
      if (stats.paused >= KW_RULES.maxPauses) break;

      // Upgraded: check with exact word boundary to prevent false positives (like blocking "warehouse" due to "house")
      if (containsExactWord(text, BLOCK_ALWAYS)) {
        Logger.log(dryTag + 'PAUSE [BLOCKED B2C TERM]: "' + text + '" | $' + cost.toFixed(2));
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }

      // No B2B intent — pause immediately (substring check to allow partials like "relocat")
      if (!containsSubstring(text, B2B_REQUIRED)) {
        Logger.log(dryTag + 'PAUSE [NO B2B INTENT]: "' + text + '" | $' + cost.toFixed(2));
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }

      // Vector overlap check
      if (containsSubstring(text, VECTOR_OVERLAP)) {
        Logger.log(dryTag + 'PAUSE [VECTOR OVERLAP]: "' + text + '" | $' + cost.toFixed(2));
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }

      // Performance rules
      if (clicks < KW_RULES.minClicks && cost < KW_RULES.maxSpend) continue;

      if (cost >= KW_RULES.maxSpend) {
        Logger.log(dryTag + 'PAUSE [MAX SPEND]: "' + text + '" | $' + cost.toFixed(2));
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }

      if (clicks > 0 && avgCpc > KW_RULES.maxCpc) {
        Logger.log(dryTag + 'PAUSE [HIGH CPC]: "' + text + '" | $' + avgCpc.toFixed(2));
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }

      if (impressions >= KW_RULES.minImpressions && ctr < KW_RULES.minCtr) {
        Logger.log(dryTag + 'PAUSE [LOW CTR]: "' + text + '" | ' + (ctr * 100).toFixed(2) + '%');
        if (!CONFIG.dryRun) kw.pause();
        stats.paused++;
        continue;
      }
    }

    // --- SEARCH TERMS ---
    var negCache = {};
    var report = AdsApp.report(
      "SELECT search_term_view.search_term, metrics.conversions, metrics.clicks, " +
      "metrics.cost_micros, campaign.id, campaign.name " +
      "FROM search_term_view " +
      "WHERE segments.date DURING " + CONFIG.dateRange + " " +
      "AND metrics.conversions = 0 " +
      "AND campaign.name LIKE '%" + CONFIG.campaignFilter + "%'"
    );

    var rows = report.rows();
    while (rows.hasNext()) {
      var row = rows.next();
      var searchTerm = row['search_term_view.search_term'].toLowerCase();
      var campaignId = row['campaign.id'];

      if (stats.negAdded >= KW_RULES.maxNegatives) break;

      var isBlocked = containsExactWord(searchTerm, BLOCK_ALWAYS);
      var isVectorTerm = containsSubstring(searchTerm, VECTOR_OVERLAP);
      var hasB2bIntent = containsSubstring(searchTerm, B2B_REQUIRED);

      var shouldBlock = false;
      var reason = '';

      if (isBlocked) {
        shouldBlock = true;
        reason = 'BLOCKED B2C TERM';
      } else if (isVectorTerm) {
        shouldBlock = true;
        reason = 'VECTOR OVERLAP';
      } else if (!hasB2bIntent) {
        shouldBlock = true;
        reason = 'NO B2B INTENT';
      }

      if (!shouldBlock) continue;

      var campIter = AdsApp.campaigns().withIds([campaignId]).get();
      if (!campIter.hasNext()) continue;
      var campaign = campIter.next();

      if (!negCache[campaignId]) negCache[campaignId] = getExistingNegatives(campaign);

      var negText = '[' + searchTerm + ']';
      if (negCache[campaignId][negText]) continue;

      Logger.log(dryTag + 'NEGATIVE [' + reason + ']: [' + searchTerm + '] → ' + campaign.getName());
      if (!CONFIG.dryRun) campaign.createNegativeKeyword(negText);
      negCache[campaignId][negText] = true;
      stats.negAdded++;
    }

    Logger.log('BMG: ' + stats.scanned + ' kw scanned, ' + stats.paused + ' paused, ' + stats.negAdded + ' negatives');
    emailBody += '\n📦 BMG: ' + stats.paused + ' keywords paused, ' + stats.negAdded + ' negatives added\n';
  })();

  // ==================================================================
  // MODULE 2: CROSS-AD-GROUP CANNIBALIZATION
  // ==================================================================
  (function crossAdGroup() {
    Logger.log('\n========== BMG CROSS-AD-GROUP ==========');

    var adGroupMap = {
      'Commercial Moving #3':   { priority: 1, match: ['commercial'] },
      'Industrial Moving #2':   { priority: 2, match: ['industrial', 'factory'] },
      'Warehouse Moving #2':    { priority: 3, match: ['warehouse'] },
      'Office Moving #2':       { priority: 4, match: ['office'] },
      'corporate Moving #2':    { priority: 5, match: ['corporate'] },
      'Business Relocation #2': { priority: 6, match: ['business', 'company', 'organization', 'headquarters'] },
      'business Moving #3':     { priority: 99, match: [] }
    };
    var catchAll = 'business Moving #3';

    function findCorrectAdGroup(term) {
      var lower = term.toLowerCase();
      var best = null;
      var bestP = 999;
      var names = Object.keys(adGroupMap);
      for (var i = 0; i < names.length; i++) {
        var cfg = adGroupMap[names[i]];
        if (cfg.match.length === 0) continue;
        for (var j = 0; j < cfg.match.length; j++) {
          if (lower.indexOf(cfg.match[j]) !== -1 && cfg.priority < bestP) {
            best = names[i];
            bestP = cfg.priority;
            break;
          }
        }
      }
      return best || catchAll;
    }

    var stats = { scanned: 0, negAdded: 0 };
    var agNegCache = {};
    var agObjCache = {};

    var report = AdsApp.report(
      "SELECT search_term_view.search_term, ad_group.id, ad_group.name, " +
      "campaign.id, campaign.name " +
      "FROM search_term_view " +
      "WHERE segments.date DURING " + CONFIG.dateRange + " " +
      "AND campaign.name LIKE '%" + CONFIG.campaignFilter + "%'"
    );

    var rows = report.rows();
    while (rows.hasNext()) {
      var row = rows.next();
      var searchTerm = row['search_term_view.search_term'].toLowerCase();
      var agId = row['ad_group.id'];
      var agName = row['ad_group.name'];

      stats.scanned++;
      if (stats.negAdded >= 300) break;

      var correctAg = findCorrectAdGroup(searchTerm);
      if (agName === correctAg) continue;

      if (!agObjCache[agId]) {
        var agIter = AdsApp.adGroups().withIds([agId]).get();
        if (!agIter.hasNext()) continue;
        agObjCache[agId] = agIter.next();
      }
      if (!agNegCache[agId]) agNegCache[agId] = getExistingNegatives(agObjCache[agId]);

      var negText = '[' + searchTerm + ']';
      if (agNegCache[agId][negText]) continue;

      Logger.log(dryTag + 'CROSS-AG: [' + searchTerm + '] in "' + agName + '" → belongs in "' + correctAg + '"');
      if (!CONFIG.dryRun) agObjCache[agId].createNegativeKeyword(negText);
      agNegCache[agId][negText] = true;
      stats.negAdded++;
    }

    Logger.log('CROSS-AG: ' + stats.scanned + ' terms, ' + stats.negAdded + ' negatives');
    emailBody += '🔀 Cross-AG: ' + stats.negAdded + ' misrouted terms fixed\n';
  })();

  // ==================================================================
  // MODULE 3: CONVERSION TRACKING AUDIT (Weekly)
  // ==================================================================
  if (isWeeklyRun) {
    (function conversionAudit() {
      Logger.log('\n========== BMG CONVERSION AUDIT ==========');
      var alerts = [];

      var campIter = AdsApp.campaigns()
        .withCondition("Name CONTAINS_IGNORE_CASE '" + CONFIG.campaignFilter + "'")
        .withCondition("Status = ENABLED")
        .get();

      while (campIter.hasNext()) {
        var campaign = campIter.next();
        var name = campaign.getName();
        var s30 = campaign.getStatsFor("LAST_30_DAYS");
        var s14 = campaign.getStatsFor("LAST_14_DAYS");
        var clicks30 = s30.getClicks();
        var conv30 = s30.getConversions();
        var cost30 = s30.getCost();
        var cr30 = clicks30 > 0 ? conv30 / clicks30 : 0;
        var cr14 = s14.getClicks() > 0 ? s14.getConversions() / s14.getClicks() : 0;

        if (clicks30 >= 100 && conv30 === 0) {
          alerts.push('🔴 "' + name + '": ' + clicks30 + ' clicks, $' + cost30.toFixed(2) + ', ZERO conversions.');
        } else if (clicks30 >= 50 && conv30 === 0) {
          alerts.push('🟡 "' + name + '": ' + clicks30 + ' clicks, $' + cost30.toFixed(2) + ', 0 conversions.');
        } else if (cr30 > 0 && cr14 > 0 && ((cr30 - cr14) / cr30) >= 0.50) {
          alerts.push('🟡 "' + name + '": Conv rate dropped ' + (((cr30 - cr14) / cr30) * 100).toFixed(0) + '%.');
        }
      }

      if (alerts.length > 0) {
        emailBody += '\n⚠️ CONVERSION TRACKING (' + alerts.length + '):\n' + alerts.join('\n') + '\n';
        emailAlerts += alerts.length;
      } else {
        emailBody += '\n✅ Conversion tracking: Healthy\n';
      }
    })();
  }

  // ==================================================================
  // MODULE 4: COMPETITOR MONITOR (Weekly)
  // ==================================================================
  if (isWeeklyRun) {
    (function competitorMonitor() {
      Logger.log('\n========== BMG COMPETITOR MONITOR ==========');
      var alerts = [];

      var report = AdsApp.report(
        "SELECT campaign.name, metrics.search_impression_share, " +
        "metrics.search_rank_lost_impression_share_rank, " +
        "metrics.search_rank_lost_impression_share_budget " +
        "FROM campaign " +
        "WHERE segments.date DURING " + CONFIG.dateRange + " " +
        "AND campaign.status = ENABLED " +
        "AND campaign.name LIKE '%" + CONFIG.campaignFilter + "%'"
      );

      var rows = report.rows();
      while (rows.hasNext()) {
        var row = rows.next();
        var name = row['campaign.name'];
        var impShare = parseFloat(row['metrics.search_impression_share']) || 0;
        var lostRank = parseFloat(row['metrics.search_rank_lost_impression_share_rank']) || 0;
        var lostBudget = parseFloat(row['metrics.search_rank_lost_impression_share_budget']) || 0;

        if (lostRank > 0.20) alerts.push('🟡 "' + name + '": Losing ' + (lostRank * 100).toFixed(1) + '% to rank.');
        if (impShare > 0 && impShare < 0.30) alerts.push('🔴 "' + name + '": Imp share only ' + (impShare * 100).toFixed(1) + '%.');
        if (lostBudget > 0.15) alerts.push('ℹ️ "' + name + '": Losing ' + (lostBudget * 100).toFixed(1) + '% to budget.');
      }

      if (alerts.length > 0) {
        emailBody += '\n🏁 COMPETITOR (' + alerts.length + '):\n' + alerts.join('\n') + '\n';
        emailAlerts += alerts.length;
      } else {
        emailBody += '\n✅ Competitors: No threats\n';
      }
    })();
  }

  // ==================================================================
  // MODULE 5: BUDGET PACING (Every run)
  // ==================================================================
  (function budgetPacing() {
    Logger.log('\n========== BMG BUDGET PACING ==========');
    var threshold = currentHour >= 14 ? 0.95 : 0.85;
    var alerts = [];

    var campIter = AdsApp.campaigns()
      .withCondition("Name CONTAINS_IGNORE_CASE '" + CONFIG.campaignFilter + "'")
      .withCondition("Status = ENABLED")
      .get();

    while (campIter.hasNext()) {
      var campaign = campIter.next();
      var name = campaign.getName();
      var budget = campaign.getBudget().getAmount();
      var spent = campaign.getStatsFor("TODAY").getCost();
      var pace = budget > 0 ? spent / budget : 0;

      if (pace >= 1.0) {
        alerts.push('🔴 "' + name + '": EXHAUSTED $' + spent.toFixed(2) + '/$' + budget.toFixed(2));
      } else if (pace >= threshold) {
        alerts.push('🟡 "' + name + '": ' + (pace * 100).toFixed(0) + '% burned $' + spent.toFixed(2) + '/$' + budget.toFixed(2));
      }
    }

    if (alerts.length > 0) {
      emailBody += '\n💰 BUDGET (' + alerts.length + '):\n' + alerts.join('\n') + '\n';
      emailAlerts += alerts.length;
    } else {
      emailBody += '\n✅ Budget: On track\n';
    }
  })();

  // ==================================================================
  // EMAIL
  // ==================================================================
  var shouldEmail = emailAlerts > 0 || isWeeklyRun || isMonthlyRun;
  if (shouldEmail) {
    var subject = emailAlerts > 0
      ? '⚠️ BMG Ads: ' + emailAlerts + ' alert(s) — ' + now.toLocaleDateString()
      : '✅ BMG Ads: All clear — ' + now.toLocaleDateString();

    var body = 'BECERRA INC — BMG REPORT\n================================\n' + emailBody;
    body += '\nDry run: ' + CONFIG.dryRun;
    body += '\nFull log in Google Ads Scripts.';

    MailApp.sendEmail(CONFIG.alertEmail, subject, body);
    Logger.log('EMAIL SENT: ' + subject);
  }
  Logger.log('=== BMG SCRIPT COMPLETE ===');
}
