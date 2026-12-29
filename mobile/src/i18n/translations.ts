import type { Lang } from '../types';

export interface TranslationStrings {
  appName: string;
  phaseBadge: string;
  languageLabel: string;
  english: string;
  marathi: string;

  // Navigation
  navHome: string;
  navAlerts: string;
  navStock: string;
  navUdhari: string;
  navBills: string;
  navReports: string;
  navMore: string;
  quickLinksTitle: string;

  // Common & Sync
  refresh: string;
  refreshing: string;
  pullToRefresh: string;
  releaseToRefresh: string;
  lastSynced: string;
  cachedOfflineBanner: string;
  neverSynced: string;
  noSnapshotTitle: string;
  noSnapshotDesc: string;
  loadErrorTitle: string;
  retry: string;
  close: string;
  back: string;
  search: string;
  itemsCount: string;
  billsCount: string;
  viewAll: string;
  loading: string;
  loadMore: string;
  loadingMore: string;

  // Auth: Login
  loginTitle: string;
  loginSubtitle: string;
  licenseKeyLabel: string;
  licenseKeyPlaceholder: string;
  licenseKeyHint: string;
  deviceNameLabel: string;
  deviceNamePlaceholder: string;
  connectButton: string;
  connectingButton: string;
  licenseRequiredError: string;
  connectFailedGeneric: string;
  requestTimeoutError: string;
  sessionResetNotice: string;
  readOnlySecurityNote: string;

  // Auth: Pending
  pendingTitle: string;
  pendingShopLabel: string;
  pendingDeviceLabel: string;
  pendingInstructionTitle: string;
  pendingInstructionBody: string;
  checkingEvery4s: string;
  checkStatusNow: string;
  checkingStatus: string;
  cancelUseAnotherKey: string;

  // Auth: Revoked / Expired / 401 / 403
  accessRevokedTitle: string;
  licenseExpiredTitle: string;
  accessDeniedTitle: string;
  reconnectButton: string;
  defaultRevokedReason: string;

  // Native Location Permission Toasts
  locationRequiredToast: string;
  locationSettingsToast: string;
  locationGpsOffToast: string;

  // Home
  todaySale: string;
  todayPurchase: string;
  cashPlusBank: string;
  cashLabel: string;
  bankLabel: string;
  customerReceivable: string;
  supplierPayable: string;
  stockAlertsTitle: string;
  expiredLabel: string;
  expiring30Label: string;
  expiring60Label: string;
  expiring90Label: string;
  lowStockLabel: string;
  topItemsTodayTitle: string;
  noSalesToday: string;
  qtyUnit: string;
  totalStockLabel: string;
  stockMrpValueLabel: string;

  // Stock
  stockTitle: string;
  stockSearchPlaceholder: string;
  filterAll: string;
  filterLowStock: string;
  filterExp30: string;
  filterExp60: string;
  filterExp90: string;
  filterExpired: string;
  batchLabel: string;
  expiryLabel: string;
  qtyLabel: string;
  reorderLabel: string;
  mrpLabel: string;
  expiredDaysAgo: string;
  expiresInDays: string;
  expiresToday: string;
  noStockMatch: string;

  // Udhari
  udhariTitle: string;
  customersToReceive: string;
  suppliersToPay: string;
  totalReceivable: string;
  totalPayable: string;
  udhariSearchPlaceholder: string;
  noOutstandingParties: string;
  ledgerTitle: string;
  openingOrEntries: string;
  dateCol: string;
  voucherCol: string;
  debitCol: string;
  creditCol: string;
  balanceCol: string;
  noLedgerEntries: string;
  loadingLedger: string;
  toReceiveTag: string;
  toPayTag: string;
  whatsappReminderBtn: string;
  noMobileNumber: string;

  // Alerts
  alertsTitle: string;
  alertFilterExpired: string;
  alertFilter30d: string;
  alertFilter60d: string;
  alertFilter90d: string;
  alertFilterLowStock: string;
  alertRange31To60: string;
  alertRange61To90: string;
  alertLowStockNote: string;
  mrpValueAtRisk: string;
  activeBatchesLabel: string;
  noAlertsEmpty: string;
  noAlertsInCategory: string;
  alertDetailTitle: string;
  shareExpiryToSupplier: string;
  expiryShareOpening: string;
  homeAlertsExpired: string;
  homeAlerts30d: string;
  homeAlertsLowStock: string;
  dlAlertsTitle: string;
  dlFilterChip: string;
  dlCriticalBadge: string;
  dlUrgentBadge: string;
  dlWarningBadge: string;
  dlNoticeBadge: string;
  dlForm20ExpiryLabel: string;
  dlForm21ExpiryLabel: string;
  dlForm20cExpiryLabel: string;
  dlNoBillingBlockNote: string;
  dlBannerExpired: string;
  dlBannerExpiring: string;

  // Notifications
  notifSectionTitle: string;
  notifToggleLabel: string;
  notifHonestCaption: string;
  notifBannerTitle: string;
  notifBannerBody: string;
  notifEnableBtn: string;
  notifNotNowBtn: string;
  notifDeniedHint: string;
  notifWebHint: string;
  notifEnabledToast: string;

  // Reports
  reportsTitle: string;
  sales30dTitle: string;
  sales30dEmpty: string;
  sales30dTapHint: string;
  monthComparisonTitle: string;
  thisMonthLabel: string;
  lastMonthLabel: string;
  topItemsMonthTitle: string;
  noTopItemsMonth: string;
  gstSummaryTitle: string;
  gstOutputLabel: string;
  gstInputLabel: string;
  gstNetPayableLabel: string;
  gstTotalLabel: string;
  gstNotRecordedNote: string;
  gstSalesBillsCount: string;
  gstPurchaseBillsCount: string;
  shareGstToCaTitle: string;
  shareGstTextBtn: string;
  shareGstPdfBtn: string;
  gstPdfError: string;
  gstPdfFallback: string;
  noReportsData: string;

  // Bills
  billsTitle: string;
  billsSubtitle90d: string;
  billsSearchPlaceholder: string;
  filterCash: string;
  filterCredit: string;
  cashPill: string;
  creditPill: string;
  walkInCustomer: string;
  noBillsMatch: string;
  billDetailTitle: string;
  loadingBill: string;
  patientCustomerLabel: string;
  doctorLabel: string;
  subTotalLabel: string;
  discountLabel: string;
  roundOffLabel: string;
  netAmountLabel: string;
  paidAmountLabel: string;
  shareWhatsApp: string;
  shareBillPdf: string;
  downloadPdf: string;
  shareAsText: string;
  generatingPdf: string;
  pdfDownloaded: string;
  pdfSavedNative: string;
  pdfDownloadFallback: string;
  pdfError: string;
  sharedNotice: string;

  // More
  moreTitle: string;
  shopDetailsTitle: string;
  addressLabel: string;
  phoneLabel: string;
  gstinLabel: string;
  drugLicenceLabel: string;
  financialYearLabel: string;
  syncStatusTitle: string;
  syncStatusReady: string;
  syncStatusPendingSnapshot: string;
  appDeviceStatusTitle: string;
  deviceStatusLabel: string;
  approvedStatus: string;
  accessModeLabel: string;
  diagnosticsTitle: string;
  diagnosticsApiHost: string;
  diagnosticsTransport: string;
  diagnosticsLastAttempt: string;
  diagnosticsStepReached: string;
  diagnosticsHttpStatus: string;
  diagnosticsServerReachable: string;
  diagnosticsYes: string;
  diagnosticsNo: string;
  diagnosticsNoAttempt: string;
  diagnosticsRunPing: string;
  diagnosticsPinging: string;
  diagnosticsOemNote: string;
  logoutButton: string;
  loggingOut: string;
}

export const TRANSLATIONS: Record<Lang, TranslationStrings> = {
  en: {
    appName: 'PMS Owner',
    phaseBadge: 'Phase 1 · Read-Only',
    languageLabel: 'Language / भाषा',
    english: 'English',
    marathi: 'मराठी',

    navHome: 'Home',
    navAlerts: 'Alerts',
    navStock: 'Stock',
    navUdhari: 'Udhari',
    navBills: 'Bills',
    navReports: 'Reports',
    navMore: 'More',
    quickLinksTitle: 'Quick Access',

    refresh: 'Refresh',
    refreshing: 'Refreshing...',
    pullToRefresh: 'Pull down to refresh',
    releaseToRefresh: 'Release to refresh',
    lastSynced: 'Last synced',
    cachedOfflineBanner: 'Offline, showing last synced',
    neverSynced: 'Not synced yet',
    noSnapshotTitle: 'Waiting for Desktop Sync',
    noSnapshotDesc:
      'Turn on Mobile App Sync in your Desktop PMS (User Management -> Mobile App Sync) and click Sync Now to view live shop data.',
    loadErrorTitle: 'Could not load data',
    retry: 'Retry',
    close: 'Close',
    back: 'Back',
    search: 'Search',
    itemsCount: 'items',
    billsCount: 'bills',
    viewAll: 'View all',
    loading: 'Loading...',
    loadMore: 'Load more',
    loadingMore: 'Loading more...',

    loginTitle: 'Connect Owner Mobile',
    loginSubtitle:
      'View live sales, stock expiry alerts, udhari ledger, and customer bills from your pharmacy desktop.',
    licenseKeyLabel: 'Shop License Key',
    licenseKeyPlaceholder: 'Paste your license key (same as Desktop PMS)',
    licenseKeyHint: 'Used once to pair this phone. Never saved on this device.',
    deviceNameLabel: 'Device Name',
    deviceNamePlaceholder: 'e.g. Owner Phone',
    connectButton: 'Connect Phone',
    connectingButton: 'Connecting...',
    licenseRequiredError: 'Please paste your shop license key.',
    connectFailedGeneric:
      'Unable to connect phone. Please check your internet connection and try again.',
    requestTimeoutError:
      'Request timed out. Please check your internet connection and retry.',
    sessionResetNotice:
      'Your previous mobile session is no longer active. Please reconnect using your shop license key.',
    readOnlySecurityNote:
      'Read-only access. Your license key is cleared immediately after pairing.',

    pendingTitle: 'Waiting for Desktop Approval',
    pendingShopLabel: 'Shop',
    pendingDeviceLabel: 'This Device',
    pendingInstructionTitle: 'How to approve',
    pendingInstructionBody:
      'Approve this phone on your Desktop PMS app (Popup or Master -> User Management -> Mobile App Sync).',
    checkingEvery4s: 'Checking automatically every 2 seconds...',
    checkStatusNow: 'Check Status',
    checkingStatus: 'Checking...',
    cancelUseAnotherKey: 'Cancel / Use another key',

    accessRevokedTitle: 'Mobile Access Revoked',
    licenseExpiredTitle: 'Shop License Expired or Inactive',
    accessDeniedTitle: 'Session Unavailable',
    reconnectButton: 'Log out & Reconnect',
    defaultRevokedReason:
      'This device was revoked or the shop license is no longer active. Please reconnect or check your desktop PMS.',

    todaySale: "Today's Sale",
    todayPurchase: "Today's Purchase",
    cashPlusBank: 'Cash + Bank Balance',
    cashLabel: 'Cash',
    bankLabel: 'Bank',
    customerReceivable: 'To Receive (Customers)',
    supplierPayable: 'To Pay (Suppliers)',
    stockAlertsTitle: 'Expiry & Low Stock Alerts',
    expiredLabel: 'Expired',
    expiring30Label: 'Exp ≤ 30d',
    expiring60Label: 'Exp ≤ 60d',
    expiring90Label: 'Exp ≤ 90d',
    lowStockLabel: 'Low Stock',
    topItemsTodayTitle: 'Top 5 Items Sold Today',
    noSalesToday: 'No sales recorded today yet.',
    qtyUnit: 'Qty',
    totalStockLabel: 'Active Batches',
    stockMrpValueLabel: 'Stock MRP Value',

    stockTitle: 'Stock & Expiry',
    stockSearchPlaceholder: 'Search medicine, company, or batch...',
    filterAll: 'All',
    filterLowStock: 'Low Stock',
    filterExp30: 'Exp 30d',
    filterExp60: 'Exp 60d',
    filterExp90: 'Exp 90d',
    filterExpired: 'Expired',
    batchLabel: 'Batch',
    expiryLabel: 'Exp',
    qtyLabel: 'Qty',
    reorderLabel: 'Reorder',
    mrpLabel: 'MRP',
    expiredDaysAgo: 'Expired {n}d ago',
    expiresInDays: '{n}d left',
    expiresToday: 'Expires today',
    noStockMatch: 'No matching stock items found.',

    udhariTitle: 'Udhari & Ledger',
    customersToReceive: 'Customers (To Receive)',
    suppliersToPay: 'Suppliers (To Pay)',
    totalReceivable: 'Total Receivable',
    totalPayable: 'Total Payable',
    udhariSearchPlaceholder: 'Search party name, city, or phone...',
    noOutstandingParties: 'No outstanding balances in this category.',
    ledgerTitle: 'Party Ledger',
    openingOrEntries: 'Recent Entries',
    dateCol: 'Date',
    voucherCol: 'Voucher',
    debitCol: 'Debit',
    creditCol: 'Credit',
    balanceCol: 'Balance',
    noLedgerEntries: 'No ledger entries synced for this party.',
    loadingLedger: 'Loading ledger...',
    toReceiveTag: 'Receivable',
    toPayTag: 'Payable',
    whatsappReminderBtn: 'WhatsApp Reminder',
    noMobileNumber: 'No mobile number',

    alertsTitle: 'Alerts',
    alertFilterExpired: 'Expired',
    alertFilter30d: 'Expiring 30d',
    alertFilter60d: '60d',
    alertFilter90d: '90d',
    alertFilterLowStock: 'Low Stock',
    alertRange31To60: '31–60 days left',
    alertRange61To90: '61–90 days left',
    alertLowStockNote: 'Excludes expired batches',
    mrpValueAtRisk: 'MRP Value',
    activeBatchesLabel: 'Active Batches',
    noAlertsEmpty: 'No alerts',
    noAlertsInCategory: 'No alerts in this section.',
    alertDetailTitle: 'Alert Details',
    shareExpiryToSupplier: 'Share expiry list to supplier',
    expiryShareOpening: 'Opening WhatsApp with expiry list...',
    homeAlertsExpired: 'Expired',
    homeAlerts30d: 'Expiring 30d',
    homeAlertsLowStock: 'Low Stock',
    dlAlertsTitle: 'Drug Licence Expiry',
    dlFilterChip: 'Drug Licence',
    dlCriticalBadge: 'EXPIRED',
    dlUrgentBadge: '7d URGENT',
    dlWarningBadge: '30d WARNING',
    dlNoticeBadge: '90d NOTICE',
    dlForm20ExpiryLabel: 'Form 20 Expiry',
    dlForm21ExpiryLabel: 'Form 21 Expiry',
    dlForm20cExpiryLabel: 'Form 20C Expiry',
    dlNoBillingBlockNote: 'Informational alert only — desktop billing continues normally.',
    dlBannerExpired: 'Drug Licence Expired',
    dlBannerExpiring: 'Drug Licence Expiring Soon',

    notifSectionTitle: 'Daily 9 AM Alert Reminder',
    notifToggleLabel: 'Daily 9:00 AM alert notification',
    notifHonestCaption: 'Uses last synced data on this phone (not real-time server push).',
    notifBannerTitle: 'Enable daily 9 AM alert summary?',
    notifBannerBody: 'Get a single morning reminder of expiring batches and low stock from your last synced snapshot. You can turn this off anytime in More.',
    notifEnableBtn: 'Enable Reminder',
    notifNotNowBtn: 'Not Now',
    notifDeniedHint: 'Notification permission is off on this phone. App works normally without reminders.',
    notifWebHint: 'Daily repeating notifications work inside the Android/iOS app.',
    notifEnabledToast: 'Daily 9:00 AM reminder scheduled.',

    reportsTitle: 'Reports & GST',
    sales30dTitle: '30-Day Daily Sales',
    sales30dEmpty: 'No sales recorded in the last 30 days.',
    sales30dTapHint: 'Tap a bar to view date, sales & bills.',
    monthComparisonTitle: 'Month Comparison',
    thisMonthLabel: 'This Month',
    lastMonthLabel: 'Last Month',
    topItemsMonthTitle: 'Top 10 Selling Items (This Month)',
    noTopItemsMonth: 'No item sales recorded this month yet.',
    gstSummaryTitle: 'GST Summary',
    gstOutputLabel: 'Output GST (Sales)',
    gstInputLabel: 'Input GST (Purchase)',
    gstNetPayableLabel: 'Net Payable (Output − Input)',
    gstTotalLabel: 'Total',
    gstNotRecordedNote: 'GST not recorded: {s} sales / {p} purchase bills',
    gstSalesBillsCount: 'Sales bills',
    gstPurchaseBillsCount: 'Purchase bills',
    shareGstToCaTitle: 'Share GST Summary to CA',
    shareGstTextBtn: 'Share Text',
    shareGstPdfBtn: 'Share PDF',
    gstPdfError: 'Could not generate GST Summary PDF. Please try again.',
    gstPdfFallback: 'Direct PDF sharing is not supported in this browser — PDF downloaded instead.',
    noReportsData: 'No synced report data yet.',

    billsTitle: 'Sales Bills',
    billsSubtitle90d: 'Last 90 days',
    billsSearchPlaceholder: 'Search bill no, patient, or customer...',
    filterCash: 'Cash',
    filterCredit: 'Credit',
    cashPill: 'Cash',
    creditPill: 'Credit',
    walkInCustomer: 'Walk-in Customer',
    noBillsMatch: 'No bills match your search.',
    billDetailTitle: 'Bill Details',
    loadingBill: 'Loading bill...',
    patientCustomerLabel: 'Patient / Customer',
    doctorLabel: 'Doctor',
    subTotalLabel: 'Sub Total',
    discountLabel: 'Discount',
    roundOffLabel: 'Round Off',
    netAmountLabel: 'Net Amount',
    paidAmountLabel: 'Paid',
    shareWhatsApp: 'Share on WhatsApp',
    shareBillPdf: 'Share Bill PDF',
    downloadPdf: 'Download PDF',
    shareAsText: 'Share as text',
    generatingPdf: 'Preparing PDF...',
    pdfDownloaded: 'PDF downloaded.',
    pdfSavedNative: 'PDF saved to Documents.',
    pdfDownloadFallback:
      'Direct PDF sharing is not supported in this browser — PDF downloaded instead.',
    pdfError: 'Could not generate or share PDF. Please try again.',
    sharedNotice: 'Opening share sheet...',

    moreTitle: 'Shop & Settings',
    shopDetailsTitle: 'Shop Details',
    addressLabel: 'Address',
    phoneLabel: 'Phone',
    gstinLabel: 'GSTIN',
    drugLicenceLabel: 'Drug Licence',
    financialYearLabel: 'Financial Year',
    syncStatusTitle: 'Sync Status',
    syncStatusReady: 'Synced from Desktop PMS',
    syncStatusPendingSnapshot: 'Waiting for first desktop sync',
    appDeviceStatusTitle: 'App & Device',
    deviceStatusLabel: 'Device Status',
    approvedStatus: 'Approved',
    accessModeLabel: 'Access Mode',
    diagnosticsTitle: 'Diagnostics',
    diagnosticsApiHost: 'API Host',
    diagnosticsTransport: 'HTTP Transport',
    diagnosticsLastAttempt: 'Last Connect Attempt',
    diagnosticsStepReached: 'Step Reached',
    diagnosticsHttpStatus: 'HTTP Status',
    diagnosticsServerReachable: 'Server Reachable',
    diagnosticsYes: 'Yes',
    diagnosticsNo: 'No',
    diagnosticsNoAttempt: 'No connect attempt recorded yet.',
    diagnosticsRunPing: 'Run Server Ping',
    diagnosticsPinging: 'Checking server...',
    diagnosticsOemNote:
      'If this URL opens in phone browser but fails inside the app, allow unrestricted Mobile data, Wi-Fi & Background data for PMS Owner in Phone Settings > Apps (Vivo iManager / Data Saver).',
    logoutButton: 'Log out this phone',
    loggingOut: 'Logging out...',

    locationRequiredToast: 'Location permission required for security.',
    locationSettingsToast:
      'Location permission blocked. Please enable location in phone Settings > PMS Owner.',
    locationGpsOffToast:
      'Unable to read GPS location. Please turn on device Location/GPS and tap Connect again.',
  },
  mr: {
    appName: 'PMS मालक',
    phaseBadge: 'टप्पा १ · फक्त पाहण्यासाठी',
    languageLabel: 'भाषा / Language',
    english: 'English',
    marathi: 'मराठी',

    navHome: 'मुख्य',
    navAlerts: 'सूचना',
    navStock: 'साठा',
    navUdhari: 'उधारी',
    navBills: 'बिले',
    navReports: 'अहवाल',
    navMore: 'अधिक',
    quickLinksTitle: 'झटपट दुवे',

    refresh: 'ताजे करा',
    refreshing: 'ताजे होत आहे...',
    pullToRefresh: 'ताजे करण्यासाठी खाली खेचा',
    releaseToRefresh: 'ताजे करण्यासाठी सोडा',
    lastSynced: 'शेवटचे सिंक',
    cachedOfflineBanner: 'ऑफलाइन, शेवटचे सिंक दाखवत आहे',
    neverSynced: 'अद्याप सिंक झालेले नाही',
    noSnapshotTitle: 'डेस्कटॉप सिंकची प्रतीक्षा आहे',
    noSnapshotDesc:
      'तुमच्या डेस्कटॉप PMS मध्ये Mobile App Sync सुरू करा (User Management -> Mobile App Sync) आणि Sync Now दाबा.',
    loadErrorTitle: 'माहिती लोड होऊ शकली नाही',
    retry: 'पुन्हा प्रयत्न करा',
    close: 'बंद करा',
    back: 'मागे',
    search: 'शोधा',
    itemsCount: 'औषधे',
    billsCount: 'बिले',
    viewAll: 'सर्व पहा',
    loading: 'लोड होत आहे...',
    loadMore: 'आणखी पहा',
    loadingMore: 'लोड होत आहे...',

    loginTitle: 'मालकाचा मोबाईल जोडा',
    loginSubtitle:
      'तुमच्या मेडिकल डेस्कटॉपवरील आजची विक्री, मुदत संपणारा साठा, उधारी खाते आणि बिले थेट मोबाईलवर पहा.',
    licenseKeyLabel: 'दुकानाची लायसन्स की',
    licenseKeyPlaceholder: 'तुमची लायसन्स की येथे पेस्ट करा',
    licenseKeyHint: 'ही की फक्त एकदाच जोडण्यासाठी वापरली जाते; फोनवर साठवली जात नाही.',
    deviceNameLabel: 'डिव्हाइसचे नाव',
    deviceNamePlaceholder: 'उदा. मालकाचा फोन',
    connectButton: 'फोन जोडा',
    connectingButton: 'जोडत आहे...',
    licenseRequiredError: 'कृपया तुमची लायसन्स की टाका.',
    connectFailedGeneric:
      'फोन जोडला जाऊ शकला नाही. कृपया इंटरनेट तपासा आणि पुन्हा प्रयत्न करा.',
    requestTimeoutError:
      'विनंतीची वेळ संपली. कृपया इंटरनेट तपासा आणि पुन्हा प्रयत्न करा.',
    sessionResetNotice:
      'तुमचे मागील मोबाइल सत्र आता सक्रिय नाही. कृपया दुकानाची लायसन्स की वापरून पुन्हा जोडा.',
    readOnlySecurityNote:
      'ही सुविधा फक्त पाहण्यासाठी आहे. जोडल्यानंतर लायसन्स की लगेच पुसली जाते.',

    pendingTitle: 'डेस्कटॉप मंजुरीची प्रतीक्षा',
    pendingShopLabel: 'दुकान',
    pendingDeviceLabel: 'हे डिव्हाइस',
    pendingInstructionTitle: 'मंजुरी कशी द्यावी',
    pendingInstructionBody:
      'तुमच्या डेस्कटॉप PMS अ‍ॅपवर या फोनला मंजुरी द्या (पॉपअप किंवा Master -> User Management -> Mobile App Sync).',
    checkingEvery4s: 'दर २ सेकंदांनी आपोआप तपासत आहे...',
    checkStatusNow: 'स्थिती तपासा',
    checkingStatus: 'तपासत आहे...',
    cancelUseAnotherKey: 'रद्द करा / दुसरी की वापरा',

    accessRevokedTitle: 'मोबाईल परवानगी रद्द केली आहे',
    licenseExpiredTitle: 'लायसन्स मुदत संपली किंवा बंद आहे',
    accessDeniedTitle: 'सत्र उपलब्ध नाही',
    reconnectButton: 'लॉग आउट करा आणि पुन्हा जोडा',
    defaultRevokedReason:
      'या फोनची परवानगी रद्द केली गेली आहे किंवा दुकानाचे लायसन्स सक्रिय नाही. कृपया डेस्कटॉप PMS तपासा.',

    todaySale: 'आजची विक्री',
    todayPurchase: 'आजची खरेदी',
    cashPlusBank: 'रोख + बँक शिल्लक',
    cashLabel: 'रोख (Cash)',
    bankLabel: 'बँक (Bank)',
    customerReceivable: 'येणे बाकी (ग्राहक)',
    supplierPayable: 'देणे बाकी (पुरवठादार)',
    stockAlertsTitle: 'मुदत व कमी साठा सूचना',
    expiredLabel: 'मुदत संपलेली',
    expiring30Label: '३० दिवसांत मुदत',
    expiring60Label: '६० दिवसांत मुदत',
    expiring90Label: '९० दिवसांत मुदत',
    lowStockLabel: 'कमी साठा',
    topItemsTodayTitle: 'आज सर्वाधिक विकलेली ५ औषधे',
    noSalesToday: 'आज अद्याप कोणतीही विक्री नोंदलेली नाही.',
    qtyUnit: 'नग',
    totalStockLabel: 'एकूण बॅचेस',
    stockMrpValueLabel: 'साठ्याची MRP किंमत',

    stockTitle: 'साठा आणि मुदत',
    stockSearchPlaceholder: 'औषध, कंपनी किंवा बॅच शोधा...',
    filterAll: 'सर्व',
    filterLowStock: 'कमी साठा',
    filterExp30: '३० दिवस',
    filterExp60: '६० दिवस',
    filterExp90: '९० दिवस',
    filterExpired: 'मुदत संपलेली',
    batchLabel: 'बॅच',
    expiryLabel: 'मुदत',
    qtyLabel: 'शिल्लक',
    reorderLabel: 'रीऑर्डर',
    mrpLabel: 'MRP',
    expiredDaysAgo: '{n} दिवसांपूर्वी संपली',
    expiresInDays: '{n} दिवस बाकी',
    expiresToday: 'आज मुदत संपते',
    noStockMatch: 'जुळणारा साठा आढळला नाही.',

    udhariTitle: 'उधारी आणि खातेवही',
    customersToReceive: 'ग्राहक (येणे बाकी)',
    suppliersToPay: 'पुरवठादार (देणे बाकी)',
    totalReceivable: 'एकूण येणे बाकी',
    totalPayable: 'एकूण देणे बाकी',
    udhariSearchPlaceholder: 'नाव, शहर किंवा मोबाईल नंबर शोधा...',
    noOutstandingParties: 'या विभागात कोणतीही उधारी बाकी नाही.',
    ledgerTitle: 'खातेवही (Ledger)',
    openingOrEntries: 'अलीकडील नोंदी',
    dateCol: 'दिनांक',
    voucherCol: 'व्हाउचर',
    debitCol: 'नावे (Dr)',
    creditCol: 'जमा (Cr)',
    balanceCol: 'शिल्लक',
    noLedgerEntries: 'या खात्याच्या नोंदी उपलब्ध नाहीत.',
    loadingLedger: 'खातेवही लोड होत आहे...',
    toReceiveTag: 'येणे',
    toPayTag: 'देणे',
    whatsappReminderBtn: 'व्हॉट्सअॅप स्मरणपत्र',
    noMobileNumber: 'मोबाईल नंबर नाही',

    alertsTitle: 'सूचना',
    alertFilterExpired: 'मुदत संपलेली',
    alertFilter30d: '३० दिवसांत',
    alertFilter60d: '६० दिवस',
    alertFilter90d: '९० दिवस',
    alertFilterLowStock: 'कमी साठा',
    alertRange31To60: '३१–६० दिवस बाकी',
    alertRange61To90: '६१–९० दिवस बाकी',
    alertLowStockNote: 'मुदत संपलेल्या बॅचेस वगळल्या आहेत',
    mrpValueAtRisk: 'MRP मूल्य',
    activeBatchesLabel: 'सक्रिय बॅचेस',
    noAlertsEmpty: 'कोणत्याही सूचना नाहीत',
    noAlertsInCategory: 'या विभागात कोणत्याही सूचना नाहीत.',
    alertDetailTitle: 'सूचना तपशील',
    shareExpiryToSupplier: 'मुदत यादी पुरवठादाराला शेअर करा',
    expiryShareOpening: 'मुदत यादीसह व्हॉट्सअॅप उघडत आहे...',
    homeAlertsExpired: 'मुदत संपलेली',
    homeAlerts30d: '३० दिवसांत',
    homeAlertsLowStock: 'कमी साठा',
    dlAlertsTitle: 'ड्रग लायसन्स मुदत',
    dlFilterChip: 'ड्रग लायसन्स',
    dlCriticalBadge: 'मुदत संपलेली',
    dlUrgentBadge: '७ दिवस तातडीचे',
    dlWarningBadge: '३० दिवस इशारा',
    dlNoticeBadge: '९० दिवस सूचना',
    dlForm20ExpiryLabel: 'फॉर्म २० मुदत',
    dlForm21ExpiryLabel: 'फॉर्म २१ मुदत',
    dlForm20cExpiryLabel: 'फॉर्म २०C मुदत',
    dlNoBillingBlockNote: 'फक्त सूचना — डेस्कटॉप बिलिंग नेहमीप्रमाणे सुरू आहे.',
    dlBannerExpired: 'ड्रग लायसन्स मुदत संपली आहे',
    dlBannerExpiring: 'ड्रग लायसन्स मुदत लवकरच संपणार आहे',

    notifSectionTitle: 'दररोज सकाळी ९ वाजता सूचना',
    notifToggleLabel: 'दररोज सकाळी ९:०० सूचना',
    notifHonestCaption: 'हा संदेश या फोनवरील शेवटच्या सिंक डेटामधून तयार होतो (थेट सर्व्हर पुश नाही).',
    notifBannerTitle: 'दररोज सकाळी ९ वाजता सारांश सूचना सुरू करायची का?',
    notifBannerBody: 'मुदत संपणाऱ्या बॅचेस आणि कमी साठ्याचा सकाळी एक छोटा सारांश मिळवा. तुम्ही अधिक सेटिंग्जमधून कधीही बंद करू शकता.',
    notifEnableBtn: 'सूचना सुरू करा',
    notifNotNowBtn: 'आत्ता नको',
    notifDeniedHint: 'या फोनवर सूचना परवानगी बंद आहे. अ‍ॅप नेहमीप्रमाणे काम करेल.',
    notifWebHint: 'दररोजच्या सूचना Android/iOS अ‍ॅपमध्ये उपलब्ध आहेत.',
    notifEnabledToast: 'दररोज सकाळी ९:०० सूचना सुरू केली.',

    reportsTitle: 'अहवाल आणि GST',
    sales30dTitle: '३० दिवसांची दैनिक विक्री',
    sales30dEmpty: 'मागील ३० दिवसांत कोणतीही विक्री नोंदलेली नाही.',
    sales30dTapHint: 'दिनांक, विक्री व बिले पाहण्यासाठी बारवर टॅप करा.',
    monthComparisonTitle: 'मासिक तुलना',
    thisMonthLabel: 'हा महिना',
    lastMonthLabel: 'मागील महिना',
    topItemsMonthTitle: 'या महिन्यातील टॉप १० विकली गेलेली औषधे',
    noTopItemsMonth: 'या महिन्यात अद्याप विक्री नोंदलेली नाही.',
    gstSummaryTitle: 'GST सारांश',
    gstOutputLabel: 'आउटपुट GST (विक्री)',
    gstInputLabel: 'इनपुट GST (खरेदी)',
    gstNetPayableLabel: 'निव्वळ देय (आउटपुट − इनपुट)',
    gstTotalLabel: 'एकूण',
    gstNotRecordedNote: 'GST न नोंदलेली: {s} विक्री / {p} खरेदी बिले',
    gstSalesBillsCount: 'विक्री बिले',
    gstPurchaseBillsCount: 'खरेदी बिले',
    shareGstToCaTitle: 'CA ला GST सारांश शेअर करा',
    shareGstTextBtn: 'मजकूर शेअर',
    shareGstPdfBtn: 'PDF शेअर',
    gstPdfError: 'GST सारांश PDF तयार होऊ शकली नाही. कृपया पुन्हा प्रयत्न करा.',
    gstPdfFallback: 'या ब्राउझरमध्ये थेट PDF शेअर उपलब्ध नाही — त्याऐवजी PDF डाउनलोड केली आहे.',
    noReportsData: 'अद्याप सिंक केलेली अहवाल माहिती नाही.',

    billsTitle: 'विक्री बिले',
    billsSubtitle90d: 'मागील ९० दिवस',
    billsSearchPlaceholder: 'बिल क्र., रुग्ण किंवा ग्राहक शोधा...',
    filterCash: 'रोख',
    filterCredit: 'उधार',
    cashPill: 'रोख',
    creditPill: 'उधार',
    walkInCustomer: 'थेट ग्राहक',
    noBillsMatch: 'जुळणारे बिल आढळले नाही.',
    billDetailTitle: 'बिलाचा तपशील',
    loadingBill: 'बिल लोड होत आहे...',
    patientCustomerLabel: 'रुग्ण / ग्राहक',
    doctorLabel: 'डॉक्टर',
    subTotalLabel: 'उपएकूण',
    discountLabel: 'सवलत',
    roundOffLabel: 'राउंड ऑफ',
    netAmountLabel: 'निव्वळ रक्कम',
    paidAmountLabel: 'जमा रक्कम',
    shareWhatsApp: 'व्हॉट्सअॅपवर शेअर करा',
    shareBillPdf: 'बिल PDF शेअर करा',
    downloadPdf: 'PDF डाउनलोड करा',
    shareAsText: 'मजकूर म्हणून शेअर करा',
    generatingPdf: 'PDF तयार होत आहे...',
    pdfDownloaded: 'PDF डाउनलोड झाली.',
    pdfSavedNative: 'PDF Documents मध्ये जतन झाली.',
    pdfDownloadFallback:
      'या ब्राउझरमध्ये थेट PDF शेअर उपलब्ध नाही — त्याऐवजी PDF डाउनलोड केली आहे.',
    pdfError: 'PDF तयार किंवा शेअर करता आली नाही. कृपया पुन्हा प्रयत्न करा.',
    sharedNotice: 'शेअर पर्याय उघडत आहे...',

    moreTitle: 'दुकान आणि सेटिंग्ज',
    shopDetailsTitle: 'दुकानाची माहिती',
    addressLabel: 'पत्ता',
    phoneLabel: 'फोन',
    gstinLabel: 'GSTIN',
    drugLicenceLabel: 'ड्रग लायसन्स',
    financialYearLabel: 'आर्थिक वर्ष',
    syncStatusTitle: 'सिंक स्थिती',
    syncStatusReady: 'डेस्कटॉप PMS मधून सिंक झाले',
    syncStatusPendingSnapshot: 'पहिल्या डेस्कटॉप सिंकची प्रतीक्षा',
    appDeviceStatusTitle: 'अ‍ॅप आणि डिव्हाइस',
    deviceStatusLabel: 'डिव्हाइस स्थिती',
    approvedStatus: 'मंजूर',
    accessModeLabel: 'वापर प्रकार',
    diagnosticsTitle: 'कनेक्शन तपासणी (Diagnostics)',
    diagnosticsApiHost: 'API सर्व्हर',
    diagnosticsTransport: 'HTTP माध्यम',
    diagnosticsLastAttempt: 'शेवटचा कनेक्ट प्रयत्न',
    diagnosticsStepReached: 'पूर्ण टप्पा',
    diagnosticsHttpStatus: 'HTTP स्थिती',
    diagnosticsServerReachable: 'सर्व्हर उपलब्धता',
    diagnosticsYes: 'होय',
    diagnosticsNo: 'नाही',
    diagnosticsNoAttempt: 'अद्याप कोणताही कनेक्ट प्रयत्न नोंदलेला नाही.',
    diagnosticsRunPing: 'सर्व्हर तपासणी करा',
    diagnosticsPinging: 'सर्व्हर तपासत आहे...',
    diagnosticsOemNote:
      'जर ही लिंक मोबाईल ब्राउझरमध्ये उघडते पण अ‍ॅपमध्ये चालत नसेल, तर Phone Settings > Apps > PMS Owner मधून Mobile data, Wi-Fi आणि Background data ला परवानगी द्या (Vivo iManager / Data Saver तपासा).',
    logoutButton: 'हा फोन लॉग आउट करा',
    loggingOut: 'लॉग आउट होत आहे...',

    locationRequiredToast: 'सुरक्षेसाठी लोकेशन परवानगी आवश्यक आहे.',
    locationSettingsToast:
      'लोकेशन परवानगी बंद आहे. कृपया फोन Settings > PMS Owner मधून लोकेशन सुरू करा.',
    locationGpsOffToast:
      'GPS लोकेशन मिळू शकले नाही. कृपया फोनचे Location/GPS सुरू करा आणि पुन्हा जोडा.',
  },
};

export function t(lang: Lang): TranslationStrings {
  return TRANSLATIONS[lang] || TRANSLATIONS.en;
}
