import { type LocaleCode, usePreferencesStore } from '@/store/usePreferencesStore';

export const LOCALE_OPTIONS: { code: LocaleCode; label: string; shortLabel: string }[] = [
  { code: 'zh-CN', label: '简体中文', shortLabel: '简' },
  { code: 'zh-TW', label: '繁體中文', shortLabel: '繁' },
  { code: 'en', label: 'English', shortLabel: 'EN' },
];

export function getLocaleNativeLabel(locale: LocaleCode): string {
  return LOCALE_OPTIONS.find((o) => o.code === locale)?.label ?? '简体中文';
}

export interface HomeScenePreset {
  id: string;
  label: string;
  prompt: string;
}

interface AppMessages {
  nav: {
    mainAria: string;
    home: string;
    workspace: string;
    login: string;
  };
  userMenu: {
    teamsSection: string;
    memberManage: string;
    joinByCode: string;
    language: string;
    createTeam: string;
    createTeamTitle: string;
    teamNamePlaceholder: string;
    createConfirm: string;
    manageTeamTitle: string;
    deleteTeam: string;
    settings: string;
    appearance: string;
    themeSystem: string;
    themeLight: string;
    themeDark: string;
    logout: string;
    logoutConfirmTitle: string;
    logoutConfirmMessage: string;
    logoutConfirmCancel: string;
    logoutConfirmAction: string;
  };
  home: {
    headline: string;
    rotatingPrompts: string[];
    presets: HomeScenePreset[];
    inputAria: string;
    sendAria: string;
    attachLabel: string;
    smartSearch: string;
    recentAria: string;
    recentTitle: string;
    newProject: string;
    allProjects: string;
    editedPrefix: string;
    canvasHint: string;
  };
  workspace: {
    personal: string;
    team: string;
    spacesHeader: string;
    projectsHeader: string;
    searchPlaceholder: string;
    filterAll: string;
    filterFolders: string;
    filterCanvases: string;
    sortRecentUpdated: string;
    sortNewestCreated: string;
    sortOldestCreated: string;
    gridView: string;
    listView: string;
    newFolder: string;
    newProject: string;
    untitledCanvas: string;
    untitledFolder: string;
    open: string;
    rename: string;
    changeCover: string;
    select: string;
    selectAll: string;
    deselectAll: string;
    moveTo: string;
    shareLink: string;
    moveToTeam: string;
    moveToPersonal: string;
    delete: string;
    editedPrefix: string;
    itemsCount: (count: number) => string;
    selectedCount: (count: number) => string;
    exitSelect: string;
    moveToFolderTip: string;
    deleteSelectedTip: string;
    renameFolderTitle: string;
    renameCanvasTitle: string;
    cancel: string;
    save: string;
    moveModalTitle: (count: number) => string;
    personalRoot: string;
    teamRoot: string;
    newFolderInlinePlaceholder: string;
    createShort: string;
    emptyTitle: string;
    emptyDesc: string;
    noMatchTitle: string;
    noMatchDesc: string;
    clearFilters: string;
    dropIntoProject: string;
    toastLoadFailed: string;
    toastCreateFailed: string;
    toastFolderCreated: string;
    toastFolderCreateFailed: string;
    toastRenameSuccess: string;
    toastRenameFailed: string;
    toastFolderDeleted: string;
    toastFolderDeleteFailed: string;
    toastCanvasDeleted: string;
    toastCanvasDeleteFailed: string;
    toastCoverUpdated: string;
    toastCoverFailed: string;
    toastFoldersLoadFailed: string;
    toastMovedToFolder: string;
    toastMovedToRoot: string;
    toastMoveFailed: string;
    toastLinkCopied: string;
    toastMovedToTeam: string;
    toastMovedToPersonal: string;
    toastBatchDeleted: (count: number) => string;
    toastBatchDeleteFailed: string;
    close: string;
    clearSearch: string;
    readOnly: string;
    pendingApproval: string;
    requestEditAccess: string;
    requestProjectEditAccess: string;
    projectMemory: string;
    projectMemoryTip: string;
    roleOwner: string;
    roleMemberCount: (count: number) => string;
    joinTeam: string;
    manageMembers: string;
    mergeDropHint: string;
    noOtherProjectsHint: string;
    toastShareOwnerOnly: string;
    toastShareEnableFailed: string;
    toastTargetProjectReadOnly: string;
    toastMergedIntoProject: string;
    confirmMoveSpace: string;
    confirmDelete: string;
    moveBatchToTeamTitle: string;
    moveSingleToTeamTitle: string;
    moveBatchToPersonalTitle: string;
    moveSingleToPersonalTitle: string;
    deleteFolderTitle: string;
    deleteBatchCanvasesTitle: string;
    deleteCanvasTitle: string;
    moveBatchToTeamDesc: (count: number, teamName: string) => string;
    moveSingleToTeamDesc: (name: string, teamName: string) => string;
    moveBatchToPersonalDesc: (count: number) => string;
    moveSingleToPersonalDesc: (name: string) => string;
    deleteFolderWithItemsDesc: (name: string, count: number) => string;
    deleteFolderEmptyDesc: (name: string) => string;
    deleteBatchCanvasesDesc: (count: number) => string;
    deleteCanvasDesc: (name: string) => string;
  };
  toast: {
    dismiss: string;
  };
  auth: {
    backHome: string;
    brandTagline: string;
    brandPoints: string[];
    loginTitle: string;
    registerTitle: string;
    pendingSubtitle: string;
    defaultSubtitle: string;
    pendingBannerTitle: string;
    attachmentTag: string;
    tabLogin: string;
    tabRegister: string;
    nickname: string;
    nicknamePlaceholder: string;
    username: string;
    usernameRegisterPlaceholder: string;
    usernameLoginPlaceholder: string;
    usernameInvalidHint: string;
    password: string;
    passwordRegisterPlaceholder: string;
    passwordLoginPlaceholder: string;
    showPassword: string;
    hidePassword: string;
    email: string;
    phone: string;
    optional: string;
    errNicknameRequired: string;
    errUsernameInvalid: string;
    errFallback: string;
    btnLoginContinue: string;
    btnLogin: string;
    btnRegisterContinue: string;
    btnRegister: string;
  };
  canvas: {
    newChat: string;
    search: string;
    assets: string;
    canvasesSection: string;
    reception: string;
    agentPanelToggle: string;
    noThreads: string;
    notLoggedIn: string;
    receptionEmptyDesc: string;
    taskBoardTitle: string;
    autoLayout: string;
    nodeText: string;
    nodeImage: string;
    nodeVideo: string;
    nodeAudio: string;
    directGenerating: string;
  };
}

const MESSAGES: Record<LocaleCode, AppMessages> = {
  'zh-CN': {
    nav: {
      mainAria: '主导航栏',
      home: '首页',
      workspace: '工作空间',
      login: '登录',
    },
    userMenu: {
      teamsSection: '团队空间',
      memberManage: '成员与邀请',
      joinByCode: '输入邀请码加入',
      language: '界面语言',
      createTeam: '新建团队',
      createTeamTitle: '新建团队',
      teamNamePlaceholder: '输入团队名称',
      createConfirm: '创建',
      manageTeamTitle: '团队设置',
      deleteTeam: '解散团队',
      settings: '设置',
      appearance: '主题外观',
      themeSystem: '系统',
      themeLight: '浅色',
      themeDark: '深色',
      logout: '退出登录',
      logoutConfirmTitle: '退出登录',
      logoutConfirmMessage: '确定退出当前账号吗？',
      logoutConfirmCancel: '取消',
      logoutConfirmAction: '退出登录',
    },
    home: {
      headline: '让未知，自然浮现',
      rotatingPrompts: [
        '拍一条 15 秒竖屏悬疑短片：统一画布基调与主角形象，生成分镜镜头、对白配音、雨夜音效与带字幕成片…',
        '做一条美食动画短片：创建胖虎主厨角色卡，连贯生成热油浇葱动态镜头、情绪独白与轻快配乐成片…',
        '上传一段参考短视频，复刻原片角色形象与原声音色，换成全新搞笑台词并合成口型同步的二创短片…',
        '上传产品实拍图，延展 3 组不同光影商业海报主视觉，并剪成一条 15 秒带拟音与配乐的品牌广告片…',
        '把奇幻故事片段改编成 4 镜动态漫剧：固定画风与双角色对白配音，铺设氛围配乐并导出粗剪成片…',
        '上传现有视频或音频，完成局部改画、智能扩图、镜头原生续拍，或一键多语种字幕翻配与人声伴奏分轨…',
      ],
      presets: [
        {
          id: 'storyboard',
          label: '影视短片',
          prompt:
            '策划并制作一条 4 镜剧情短片：先确立画布基调与角色设定，依次生成分镜脚本、连贯关键帧与高清动态镜头，搭配角色配音、场景音效与配乐合成带字幕成片。故事主题是：',
        },
        {
          id: 'anime_comic',
          label: '漫剧与动画',
          prompt:
            '创作一条动画/动态漫剧短片：先统一美术画风与主角角色卡，规划 4 镜分镜演出并生成动态画面，配好角色情感台词、动作拟音与背景配乐后导出成片。故事设定是：',
        },
        {
          id: 'commercial',
          label: '广告与海报',
          prompt:
            '围绕以下产品或品牌（可附实拍图）设计 3 组不同光影构图的商业主视觉海报，并制作一条 15 秒带场景音效、口播与配乐的品牌广告短片。产品与卖点是：',
        },
        {
          id: 'clone_remake',
          label: '同款复刻二创',
          prompt:
            '基于我上传的参考视频或音频，提取并复刻其中的角色形象与原声音色，保持样貌和声线一致，演绎一段全新台词并合成完整二创视频。新台词或剧情是：',
        },
        {
          id: 'character',
          label: '角色与音色',
          prompt:
            '创建一套可跨镜头复用的角色与音色资产卡：生成高清正面面部特写与全身多角度定妆照，绑定契合人设的专属音色并试录一句标志性情绪台词。角色设定是：',
        },
        {
          id: 'video_edit_dub',
          label: '改片与翻配',
          prompt:
            '结合我上传的图片、视频或音频，完成局部元素修改、智能扩图、镜头原生延长、多语种翻译配音（含时间轴字幕）或人声伴奏音效分轨。具体修改需求是：',
        },
      ],
      inputAria: '输入你的创作需求',
      sendAria: '开始在画布中创作',
      attachLabel: '参考素材',
      smartSearch: '联网检索',
      recentAria: '最近画布',
      recentTitle: '最近画布',
      newProject: '新建空白画布',
      allProjects: '全部画布',
      editedPrefix: '更新于',
      canvasHint: '打开画布继续创作',
    },
    workspace: {
      personal: '个人空间',
      team: '团队空间',
      spacesHeader: '工作空间',
      projectsHeader: '项目列表',
      searchPlaceholder: '搜索项目或画布…',
      filterAll: '全部内容',
      filterFolders: '仅看项目',
      filterCanvases: '仅看画布',
      sortRecentUpdated: '最近更新',
      sortNewestCreated: '最新创建',
      sortOldestCreated: '最早创建',
      gridView: '网格视图',
      listView: '列表视图',
      newFolder: '新建项目',
      newProject: '新建画布',
      untitledCanvas: '未命名画布',
      untitledFolder: '未命名项目',
      open: '打开',
      rename: '重命名',
      changeCover: '更换封面',
      select: '批量选择',
      selectAll: '全选',
      deselectAll: '取消全选',
      moveTo: '移动至…',
      shareLink: '分享链接',
      moveToTeam: '移至团队空间',
      moveToPersonal: '移至个人空间',
      delete: '删除',
      editedPrefix: '更新于',
      itemsCount: (n) => `${n} 个画布`,
      selectedCount: (n) => `已选 ${n} 项`,
      exitSelect: '完成',
      moveToFolderTip: '移入项目',
      deleteSelectedTip: '批量删除',
      renameFolderTitle: '重命名项目',
      renameCanvasTitle: '重命名画布',
      cancel: '取消',
      save: '保存',
      moveModalTitle: (n) => `将 ${n} 个画布移动至`,
      personalRoot: '个人空间根目录（独立画布）',
      teamRoot: '团队空间根目录（独立画布）',
      newFolderInlinePlaceholder: '或输入名称新建项目…',
      createShort: '新建',
      emptyTitle: '还没有画布或项目',
      emptyDesc: '创建一张空白画布，或新建项目归档系列分镜。',
      noMatchTitle: '未找到匹配内容',
      noMatchDesc: '换个关键词试试，或清空当前筛选条件。',
      clearFilters: '清空筛选',
      dropIntoProject: '松手移入此项目',
      toastLoadFailed: '加载工作空间失败',
      toastCreateFailed: '新建画布失败',
      toastFolderCreated: '项目已创建',
      toastFolderCreateFailed: '新建项目失败',
      toastRenameSuccess: '已更新名称',
      toastRenameFailed: '重命名失败',
      toastFolderDeleted: '项目已删除',
      toastFolderDeleteFailed: '删除项目失败',
      toastCanvasDeleted: '画布已删除',
      toastCanvasDeleteFailed: '删除画布失败',
      toastCoverUpdated: '封面已更新',
      toastCoverFailed: '更换封面失败',
      toastFoldersLoadFailed: '加载项目列表失败',
      toastMovedToFolder: '已移入项目',
      toastMovedToRoot: '已移出为独立画布',
      toastMoveFailed: '移动失败',
      toastLinkCopied: '分享链接已复制',
      toastMovedToTeam: '已移至团队空间',
      toastMovedToPersonal: '已移至个人空间',
      toastBatchDeleted: (n) => `已删除 ${n} 个画布`,
      toastBatchDeleteFailed: '批量删除失败',
      close: '关闭',
      clearSearch: '清空搜索',
      readOnly: '只读',
      pendingApproval: '审批中…',
      requestEditAccess: '申请编辑权限',
      requestProjectEditAccess: '申请项目编辑权限',
      projectMemory: '项目记忆',
      projectMemoryTip: '管理该项目内所有画布共享的记忆设定',
      roleOwner: '创建者',
      roleMemberCount: (n) => `成员 · ${n}`,
      joinTeam: '加入团队',
      manageMembers: '成员管理',
      mergeDropHint: '松手合并新建项目',
      noOtherProjectsHint: '暂无其他可移入的项目，可在下方输入名称新建项目',
      toastShareOwnerOnly: '仅画布创建者可开启公开分享链接',
      toastShareEnableFailed: '开启分享链接失败',
      toastTargetProjectReadOnly: '目标项目为只读，无法移入画布',
      toastMergedIntoProject: '已新建项目并归入两张画布',
      confirmMoveSpace: '确认转移',
      confirmDelete: '确认删除',
      moveBatchToTeamTitle: '批量转移至团队空间',
      moveSingleToTeamTitle: '转移至团队空间',
      moveBatchToPersonalTitle: '批量转移至个人空间',
      moveSingleToPersonalTitle: '转移至个人空间',
      deleteFolderTitle: '删除项目',
      deleteBatchCanvasesTitle: '批量删除画布',
      deleteCanvasTitle: '删除画布',
      moveBatchToTeamDesc: (n, team) =>
        `确定要将选中的 ${n} 个画布转移至团队「${team}」吗？团队成员可查看，未获编辑权限的成员需申请并获批准后才能编辑。`,
      moveSingleToTeamDesc: (name, team) =>
        `确定要将画布「${name}」转移至团队「${team}」吗？团队成员可查看，未获编辑权限的成员需申请并获批准后才能编辑。`,
      moveBatchToPersonalDesc: (n) =>
        `确定要将选中的 ${n} 个画布转移至个人空间吗？转移后其他团队成员将无法继续访问这些画布。`,
      moveSingleToPersonalDesc: (name) =>
        `确定要将画布「${name}」转移至个人空间吗？转移后其他团队成员将无法继续访问该画布。`,
      deleteFolderWithItemsDesc: (name, n) =>
        `确定要删除项目「${name}」吗？该项目及其包含的 ${n} 个画布将被一并永久删除，无法恢复。`,
      deleteFolderEmptyDesc: (name) => `确定要删除项目「${name}」吗？删除后将无法恢复。`,
      deleteBatchCanvasesDesc: (n) =>
        `确定要删除选中的 ${n} 个画布吗？画布内的所有节点、连线与对话都将被永久删除，无法恢复。`,
      deleteCanvasDesc: (name) =>
        `确定要删除画布「${name}」吗？画布内的所有节点、连线与对话都将被永久删除，无法恢复。`,
    },
    toast: {
      dismiss: '关闭提示',
    },
    auth: {
      backHome: '返回首页',
      brandTagline: '在同一张无限画布上，完成剧本、画面、镜头与声音的协同创作。',
      brandPoints: [
        'Agent 理解整张画布拓扑，自动串联首尾帧与角色设定',
        '支持节点直连精调、局部涂抹重绘与无损音视频修剪',
        '个人 API 密钥加密隔离，团队权限精细可控',
      ],
      loginTitle: '登录 Lumen',
      registerTitle: '创建 Lumen 账号',
      pendingSubtitle: '登录后将自动创建画布并继续刚才的创作指令',
      defaultSubtitle: '进入你的多模态无限画布工作台',
      pendingBannerTitle: '待继续的创作指令',
      attachmentTag: '[参考素材]',
      tabLogin: '登录',
      tabRegister: '注册',
      nickname: '显示昵称',
      nicknamePlaceholder: '你的名字或称呼',
      username: '用户名',
      usernameRegisterPlaceholder: '仅限英文字母与数字',
      usernameLoginPlaceholder: '输入用户名',
      usernameInvalidHint: '用户名仅支持英文字母和数字，不含空格或符号',
      password: '密码',
      passwordRegisterPlaceholder: '不少于 6 位字符',
      passwordLoginPlaceholder: '输入密码',
      showPassword: '显示密码',
      hidePassword: '隐藏密码',
      email: '邮箱',
      phone: '手机号',
      optional: '选填',
      errNicknameRequired: '请填写显示昵称',
      errUsernameInvalid: '用户名仅支持英文字母和数字',
      errFallback: '请求失败，请稍后再试',
      btnLoginContinue: '登录并继续创作',
      btnLogin: '登录',
      btnRegisterContinue: '注册并继续创作',
      btnRegister: '创建账号',
    },
    canvas: {
      newChat: '新建会话',
      search: '搜索节点',
      assets: '素材库',
      canvasesSection: '画布列表',
      reception: 'Agent',
      agentPanelToggle: 'Agent 面板',
      noThreads: '暂无会话',
      notLoggedIn: '访客',
      receptionEmptyDesc:
        '输入想法、@ 引用节点或框选画面局部，Agent 会在画布上规划分镜并并行生成图文、视频与音频。',
      taskBoardTitle: '任务进度',
      autoLayout: '整理排版',
      nodeText: '文本节点',
      nodeImage: '图片节点',
      nodeVideo: '视频节点',
      nodeAudio: '音频节点',
      directGenerating: '正在生成…',
    },
  },

  'zh-TW': {
    nav: {
      mainAria: '主導覽列',
      home: '首頁',
      workspace: '工作空間',
      login: '登入',
    },
    userMenu: {
      teamsSection: '團隊空間',
      memberManage: '成員與邀請',
      joinByCode: '輸入邀請碼加入',
      language: '介面語言',
      createTeam: '新增團隊',
      createTeamTitle: '新增團隊',
      teamNamePlaceholder: '輸入團隊名稱',
      createConfirm: '建立',
      manageTeamTitle: '團隊設定',
      deleteTeam: '解散團隊',
      settings: '設定',
      appearance: '主題外觀',
      themeSystem: '系統',
      themeLight: '淺色',
      themeDark: '深色',
      logout: '登出',
      logoutConfirmTitle: '退出登入',
      logoutConfirmMessage: '確定退出目前帳號嗎？',
      logoutConfirmCancel: '取消',
      logoutConfirmAction: '退出登入',
    },
    home: {
      headline: '讓未知，自然浮現',
      rotatingPrompts: [
        '拍一條 15 秒直式懸疑短片：統一畫布基調與主角形象，生成分鏡鏡頭、對白配音、雨夜音效與帶字幕成片…',
        '做一條美食動畫短片：建立胖虎主廚角色卡，連貫生成熱油澆蔥動態鏡頭、情緒獨白與輕快配樂成片…',
        '上傳一段參考短影片，復刻原片角色形象與原聲音色，換成全新搞笑台詞並合成口型同步的二創短片…',
        '上傳產品實拍圖，延展 3 組不同光影商業海報主視覺，並剪成一條 15 秒帶擬音與配樂的品牌廣告片…',
        '把奇幻故事片段改編成 4 鏡動態漫劇：固定畫風與雙角色對白配音，鋪設氛圍配樂並匯出粗剪成片…',
        '上傳現有影片或音訊，完成局部改畫、智慧擴圖、鏡頭原生續拍，或一鍵多語種字幕翻配與人聲伴奏分軌…',
      ],
      presets: [
        {
          id: 'storyboard',
          label: '影視短片',
          prompt:
            '企劃並製作一條 4 鏡劇情短片：先確立畫布基調與角色設定，依序生成分鏡腳本、連貫關鍵影格與高畫質動態鏡頭，搭配角色配音、場景音效與配樂合成帶字幕成片。故事主題是：',
        },
        {
          id: 'anime_comic',
          label: '漫劇與動畫',
          prompt:
            '創作一條動畫/動態漫劇短片：先統一美術畫風與主角角色卡，規劃 4 鏡分鏡演出並生成動態畫面，配好角色情感台詞、動作擬音與背景配樂後匯出成片。故事設定是：',
        },
        {
          id: 'commercial',
          label: '廣告與海報',
          prompt:
            '圍繞以下產品或品牌（可附實拍圖）設計 3 組不同光影構圖的商業主視覺海報，並製作一條 15 秒帶場景音效、口播與配樂的品牌廣告短片。產品與賣點是：',
        },
        {
          id: 'clone_remake',
          label: '同款復刻二創',
          prompt:
            '基於我上傳的參考影片或音訊，擷取並復刻其中的角色形象與原聲音色，保持樣貌與聲線一致，演繹一段全新台詞並合成完整二創影片。新台詞或劇情是：',
        },
        {
          id: 'character',
          label: '角色與音色',
          prompt:
            '建立一套可跨鏡頭複用的角色與音色資產卡：生成高畫質正面臉部特寫與全身多角度定妝照，綁定契合人設的專屬音色並試錄一句標誌性情緒台詞。角色設定是：',
        },
        {
          id: 'video_edit_dub',
          label: '改片與翻配',
          prompt:
            '結合我上傳的圖片、影片或音訊，完成局部元素修改、智慧擴圖、鏡頭原生延長、多語種翻譯配音（含時間軸字幕）或人聲伴奏音效分軌。具體修改需求是：',
        },
      ],
      inputAria: '輸入你的創作需求',
      sendAria: '開始在畫布中創作',
      attachLabel: '參考素材',
      smartSearch: '聯網檢索',
      recentAria: '最近畫布',
      recentTitle: '最近畫布',
      newProject: '新增空白畫布',
      allProjects: '全部畫布',
      editedPrefix: '更新於',
      canvasHint: '開啟畫布繼續創作',
    },
    workspace: {
      personal: '個人空間',
      team: '團隊空間',
      spacesHeader: '工作空間',
      projectsHeader: '專案清單',
      searchPlaceholder: '搜尋專案或畫布…',
      filterAll: '全部內容',
      filterFolders: '僅看專案',
      filterCanvases: '僅看畫布',
      sortRecentUpdated: '最近更新',
      sortNewestCreated: '最新建立',
      sortOldestCreated: '最早建立',
      gridView: '網格檢視',
      listView: '清單檢視',
      newFolder: '新增專案',
      newProject: '新增畫布',
      untitledCanvas: '未命名畫布',
      untitledFolder: '未命名專案',
      open: '開啟',
      rename: '重新命名',
      changeCover: '更換封面',
      select: '批次選擇',
      selectAll: '全選',
      deselectAll: '取消全選',
      moveTo: '移動至…',
      shareLink: '分享連結',
      moveToTeam: '移至團隊空間',
      moveToPersonal: '移至個人空間',
      delete: '刪除',
      editedPrefix: '更新於',
      itemsCount: (n) => `${n} 個畫布`,
      selectedCount: (n) => `已選 ${n} 項`,
      exitSelect: '完成',
      moveToFolderTip: '移入專案',
      deleteSelectedTip: '批次刪除',
      renameFolderTitle: '重新命名專案',
      renameCanvasTitle: '重新命名畫布',
      cancel: '取消',
      save: '儲存',
      moveModalTitle: (n) => `將 ${n} 個畫布移動至`,
      personalRoot: '個人空間根目錄（獨立畫布）',
      teamRoot: '團隊空間根目錄（獨立畫布）',
      newFolderInlinePlaceholder: '或輸入名稱新增專案…',
      createShort: '新增',
      emptyTitle: '還沒有畫布或專案',
      emptyDesc: '建立一張空白畫布，或新增專案歸檔系列分鏡。',
      noMatchTitle: '找不到符合內容',
      noMatchDesc: '換個關鍵字試試，或清除目前篩選條件。',
      clearFilters: '清除篩選',
      dropIntoProject: '放開移入此專案',
      toastLoadFailed: '載入工作空間失敗',
      toastCreateFailed: '新增畫布失敗',
      toastFolderCreated: '專案已建立',
      toastFolderCreateFailed: '新增專案失敗',
      toastRenameSuccess: '已更新名稱',
      toastRenameFailed: '重新命名失敗',
      toastFolderDeleted: '專案已刪除',
      toastFolderDeleteFailed: '刪除專案失敗',
      toastCanvasDeleted: '畫布已刪除',
      toastCanvasDeleteFailed: '刪除畫布失敗',
      toastCoverUpdated: '封面已更新',
      toastCoverFailed: '更換封面失敗',
      toastFoldersLoadFailed: '載入專案清單失敗',
      toastMovedToFolder: '已移入專案',
      toastMovedToRoot: '已移出為獨立畫布',
      toastMoveFailed: '移動失敗',
      toastLinkCopied: '分享連結已複製',
      toastMovedToTeam: '已移至團隊空間',
      toastMovedToPersonal: '已移至個人空間',
      toastBatchDeleted: (n) => `已刪除 ${n} 個畫布`,
      toastBatchDeleteFailed: '批次刪除失敗',
      close: '關閉',
      clearSearch: '清除搜尋',
      readOnly: '唯讀',
      pendingApproval: '審批中…',
      requestEditAccess: '申請編輯權限',
      requestProjectEditAccess: '申請專案編輯權限',
      projectMemory: '專案記憶',
      projectMemoryTip: '管理該專案內所有畫布共享的記憶設定',
      roleOwner: '建立者',
      roleMemberCount: (n) => `成員 · ${n}`,
      joinTeam: '加入團隊',
      manageMembers: '成員管理',
      mergeDropHint: '放開合併新建專案',
      noOtherProjectsHint: '尚無其他可移入的專案，可在下方輸入名稱新增專案',
      toastShareOwnerOnly: '僅畫布建立者可開啟公開分享連結',
      toastShareEnableFailed: '開啟分享連結失敗',
      toastTargetProjectReadOnly: '目標專案為唯讀，無法移入畫布',
      toastMergedIntoProject: '已新增專案並歸入兩張畫布',
      confirmMoveSpace: '確認轉移',
      confirmDelete: '確認刪除',
      moveBatchToTeamTitle: '批次轉移至團隊空間',
      moveSingleToTeamTitle: '轉移至團隊空間',
      moveBatchToPersonalTitle: '批次轉移至個人空間',
      moveSingleToPersonalTitle: '轉移至個人空間',
      deleteFolderTitle: '刪除專案',
      deleteBatchCanvasesTitle: '批次刪除畫布',
      deleteCanvasTitle: '刪除畫布',
      moveBatchToTeamDesc: (n, team) =>
        `確定要將選中的 ${n} 個畫布轉移至團隊「${team}」嗎？團隊成員可檢視，未獲編輯權限的成員需申請並獲批准後才能編輯。`,
      moveSingleToTeamDesc: (name, team) =>
        `確定要將畫布「${name}」轉移至團隊「${team}」嗎？團隊成員可檢視，未獲編輯權限的成員需申請並獲批准後才能編輯。`,
      moveBatchToPersonalDesc: (n) =>
        `確定要將選中的 ${n} 個畫布轉移至個人空間嗎？轉移後其他團隊成員將無法繼續存取這些畫布。`,
      moveSingleToPersonalDesc: (name) =>
        `確定要將畫布「${name}」轉移至個人空間嗎？轉移後其他團隊成員將無法繼續存取該畫布。`,
      deleteFolderWithItemsDesc: (name, n) =>
        `確定要刪除專案「${name}」嗎？該專案及其包含的 ${n} 個畫布將被一併永久刪除，無法復原。`,
      deleteFolderEmptyDesc: (name) => `確定要刪除專案「${name}」嗎？刪除後將無法復原。`,
      deleteBatchCanvasesDesc: (n) =>
        `確定要刪除選中的 ${n} 個畫布嗎？畫布內的所有節點、連線與對話都將被永久刪除，無法復原。`,
      deleteCanvasDesc: (name) =>
        `確定要刪除畫布「${name}」嗎？畫布內的所有節點、連線與對話都將被永久刪除，無法復原。`,
    },
    toast: {
      dismiss: '關閉提示',
    },
    auth: {
      backHome: '返回首頁',
      brandTagline: '在同一張無限畫布上，完成劇本、畫面、鏡頭與聲音的協同創作。',
      brandPoints: [
        'Agent 理解整張畫布拓撲，自動串聯首尾幀與角色設定',
        '支援節點直連精調、局部塗抹重繪與無損音視訊修剪',
        '個人 API 金鑰加密隔離，團隊權限精細可控',
      ],
      loginTitle: '登入 Lumen',
      registerTitle: '建立 Lumen 帳號',
      pendingSubtitle: '登入後將自動建立畫布並繼續剛才的創作指令',
      defaultSubtitle: '進入你的多模態無限畫布工作台',
      pendingBannerTitle: '待繼續的創作指令',
      attachmentTag: '[參考素材]',
      tabLogin: '登入',
      tabRegister: '註冊',
      nickname: '顯示暱稱',
      nicknamePlaceholder: '你的名字或稱呼',
      username: '使用者名稱',
      usernameRegisterPlaceholder: '僅限英文字母與數字',
      usernameLoginPlaceholder: '輸入使用者名稱',
      usernameInvalidHint: '使用者名稱僅支援英文字母與數字，不含空格或符號',
      password: '密碼',
      passwordRegisterPlaceholder: '不少於 6 個字元',
      passwordLoginPlaceholder: '輸入密碼',
      showPassword: '顯示密碼',
      hidePassword: '隱藏密碼',
      email: '電子郵件',
      phone: '手機號碼',
      optional: '選填',
      errNicknameRequired: '請填寫顯示暱稱',
      errUsernameInvalid: '使用者名稱僅支援英文字母與數字',
      errFallback: '請求失敗，請稍後再試',
      btnLoginContinue: '登入並繼續創作',
      btnLogin: '登入',
      btnRegisterContinue: '註冊並繼續創作',
      btnRegister: '建立帳號',
    },
    canvas: {
      newChat: '新增會話',
      search: '搜尋節點',
      assets: '素材庫',
      canvasesSection: '畫布清單',
      reception: 'Agent',
      agentPanelToggle: 'Agent 面板',
      noThreads: '暫無會話',
      notLoggedIn: '訪客',
      receptionEmptyDesc:
        '輸入想法、@ 引用節點或框選畫面局部，Agent 會在畫布上規劃分鏡並並行生成圖文、影片與音訊。',
      taskBoardTitle: '任務進度',
      autoLayout: '整理排版',
      nodeText: '文字節點',
      nodeImage: '圖片節點',
      nodeVideo: '影片節點',
      nodeAudio: '音訊節點',
      directGenerating: '正在生成…',
    },
  },

  en: {
    nav: {
      mainAria: 'Primary navigation',
      home: 'Home',
      workspace: 'Workspace',
      login: 'Sign in',
    },
    userMenu: {
      teamsSection: 'Teams',
      memberManage: 'Members & Invite',
      joinByCode: 'Join via Code',
      language: 'Language',
      createTeam: 'New Team',
      createTeamTitle: 'Create Team',
      teamNamePlaceholder: 'Team name',
      createConfirm: 'Create',
      manageTeamTitle: 'Team Settings',
      deleteTeam: 'Delete Team',
      settings: 'Settings',
      appearance: 'Theme',
      themeSystem: 'Auto',
      themeLight: 'Light',
      themeDark: 'Dark',
      logout: 'Sign out',
      logoutConfirmTitle: 'Sign out',
      logoutConfirmMessage: 'Sign out of your current account?',
      logoutConfirmCancel: 'Cancel',
      logoutConfirmAction: 'Sign out',
    },
    home: {
      headline: 'Let the unseen surface',
      rotatingPrompts: [
        'Produce a 15s vertical suspense short: set canvas tone & character anchors, shots, dialogue, rain foley, and subtitled cut...',
        'Create a gourmet animated short: design a chef character card, dynamic cooking shots, expressive monologue, and upbeat score...',
        'Upload a reference clip to clone its character look and voice timbre into a lip-synced remake with brand-new dialogue...',
        'Upload a product photo to design 3 studio-lit commercial posters and a 15s brand ad with foley and background music...',
        'Adapt a fantasy scene into a 4-shot motion comic with consistent art direction, dual-voice dialogue, and rough-cut export...',
        'Upload an image, video, or audio to swap elements, AI-outpaint, natively extend shots, dub languages, or split stems...',
      ],
      presets: [
        {
          id: 'storyboard',
          label: 'Short Film',
          prompt:
            'Plan and produce a 4-shot narrative short film: establish canvas tone and character design, write the storyboard, generate keyframes and HD video shots, and assemble a subtitled rough cut with voiceover, foley, and score. Story theme: ',
        },
        {
          id: 'anime_comic',
          label: 'Anime & Comic',
          prompt:
            'Create an animated / motion-comic short: lock art style and protagonist character card, stage 4 dynamic shots, add expressive character dialogue, foley SFX, and background music, and export the final cut. Concept: ',
        },
        {
          id: 'commercial',
          label: 'Ads & Posters',
          prompt:
            'Design 3 studio-lit commercial hero posters around my product/brand (photo optional) and produce a 15s brand showcase video complete with voiceover, foley, and music. Product & key selling points: ',
        },
        {
          id: 'clone_remake',
          label: 'Voice & Look Remake',
          prompt:
            'From my uploaded reference video or audio, clone the character appearance and original voice timbre, perform a brand-new script with consistent identity, and assemble the remake video. New script or idea: ',
        },
        {
          id: 'character',
          label: 'Character & Voice',
          prompt:
            'Build a reusable character & voice asset card: generate clean close-up and full-body multi-angle turnaround portraits, bind a matching signature voice, and record an expressive sample line. Character bio: ',
        },
        {
          id: 'video_edit_dub',
          label: 'Edit & Dub',
          prompt:
            'Using my uploaded image, video, or audio, perform local inpaint edits, AI outpainting, native shot extension, multilingual dubbing with timed subtitles, or vocal/music/SFX stem separation. My goal: ',
        },
      ],
      inputAria: 'Describe what you want to build',
      sendAria: 'Open in Canvas',
      attachLabel: 'Reference',
      smartSearch: 'Web Search',
      recentAria: 'Recent canvases',
      recentTitle: 'Recent Canvases',
      newProject: 'New Blank Canvas',
      allProjects: 'All Canvases',
      editedPrefix: 'Updated',
      canvasHint: 'Open canvas',
    },
    workspace: {
      personal: 'Personal',
      team: 'Team Space',
      spacesHeader: 'Spaces',
      projectsHeader: 'Projects',
      searchPlaceholder: 'Search projects or canvases...',
      filterAll: 'All Items',
      filterFolders: 'Projects',
      filterCanvases: 'Canvases',
      sortRecentUpdated: 'Recently Updated',
      sortNewestCreated: 'Newest Created',
      sortOldestCreated: 'Oldest Created',
      gridView: 'Grid View',
      listView: 'List View',
      newFolder: 'New Project',
      newProject: 'New Canvas',
      untitledCanvas: 'Untitled Canvas',
      untitledFolder: 'Untitled Project',
      open: 'Open',
      rename: 'Rename',
      changeCover: 'Change Cover',
      select: 'Select',
      selectAll: 'Select All',
      deselectAll: 'Deselect All',
      moveTo: 'Move to...',
      shareLink: 'Share Link',
      moveToTeam: 'Move to Team',
      moveToPersonal: 'Move to Personal',
      delete: 'Delete',
      editedPrefix: 'Updated',
      itemsCount: (n) => `${n} ${n === 1 ? 'canvas' : 'canvases'}`,
      selectedCount: (n) => `${n} selected`,
      exitSelect: 'Done',
      moveToFolderTip: 'Move to project',
      deleteSelectedTip: 'Delete selected',
      renameFolderTitle: 'Rename Project',
      renameCanvasTitle: 'Rename Canvas',
      cancel: 'Cancel',
      save: 'Save',
      moveModalTitle: (n) => `Move ${n} ${n === 1 ? 'canvas' : 'canvases'} to`,
      personalRoot: 'Personal Root (Standalone)',
      teamRoot: 'Team Root (Standalone)',
      newFolderInlinePlaceholder: 'Or enter new project name...',
      createShort: 'Create',
      emptyTitle: 'No canvases or projects yet',
      emptyDesc: 'Start a blank canvas or create a project to organize episodes.',
      noMatchTitle: 'No matching items',
      noMatchDesc: 'Try another keyword or clear active filters.',
      clearFilters: 'Clear Filters',
      dropIntoProject: 'Drop into project',
      toastLoadFailed: 'Failed to load workspace',
      toastCreateFailed: 'Failed to create canvas',
      toastFolderCreated: 'Project created',
      toastFolderCreateFailed: 'Failed to create project',
      toastRenameSuccess: 'Name updated',
      toastRenameFailed: 'Rename failed',
      toastFolderDeleted: 'Project deleted',
      toastFolderDeleteFailed: 'Failed to delete project',
      toastCanvasDeleted: 'Canvas deleted',
      toastCanvasDeleteFailed: 'Failed to delete canvas',
      toastCoverUpdated: 'Cover updated',
      toastCoverFailed: 'Failed to update cover',
      toastFoldersLoadFailed: 'Failed to load projects',
      toastMovedToFolder: 'Moved to project',
      toastMovedToRoot: 'Moved out as standalone canvas',
      toastMoveFailed: 'Move failed',
      toastLinkCopied: 'Share link copied',
      toastMovedToTeam: 'Moved to Team Space',
      toastMovedToPersonal: 'Moved to Personal',
      toastBatchDeleted: (n) => `Deleted ${n} ${n === 1 ? 'canvas' : 'canvases'}`,
      toastBatchDeleteFailed: 'Batch delete failed',
      close: 'Close',
      clearSearch: 'Clear search',
      readOnly: 'Read-only',
      pendingApproval: 'Pending…',
      requestEditAccess: 'Request Edit Access',
      requestProjectEditAccess: 'Request Project Edit Access',
      projectMemory: 'Project Memory',
      projectMemoryTip: 'Manage shared memories across all canvases in this project',
      roleOwner: 'Owner',
      roleMemberCount: (n) => `Member · ${n}`,
      joinTeam: 'Join Team',
      manageMembers: 'Members',
      mergeDropHint: 'Drop to group into new project',
      noOtherProjectsHint: 'No other projects yet — create one below to move into.',
      toastShareOwnerOnly: 'Only the canvas owner can enable a public share link',
      toastShareEnableFailed: 'Failed to enable share link',
      toastTargetProjectReadOnly: 'Target project is read-only; cannot move canvas into it',
      toastMergedIntoProject: 'Created new project with both canvases',
      confirmMoveSpace: 'Confirm Transfer',
      confirmDelete: 'Delete',
      moveBatchToTeamTitle: 'Move Canvases to Team Space',
      moveSingleToTeamTitle: 'Move to Team Space',
      moveBatchToPersonalTitle: 'Move Canvases to Personal Space',
      moveSingleToPersonalTitle: 'Move to Personal Space',
      deleteFolderTitle: 'Delete Project',
      deleteBatchCanvasesTitle: 'Delete Canvases',
      deleteCanvasTitle: 'Delete Canvas',
      moveBatchToTeamDesc: (n, team) =>
        `Move ${n} selected canvases to team "${team}"? Team members can view. Members without edit access must request approval to edit.`,
      moveSingleToTeamDesc: (name, team) =>
        `Move canvas "${name}" to team "${team}"? Team members can view. Members without edit access must request approval to edit.`,
      moveBatchToPersonalDesc: (n) =>
        `Move ${n} selected canvases to Personal Space? Other team members will lose access to them.`,
      moveSingleToPersonalDesc: (name) =>
        `Move canvas "${name}" to Personal Space? Other team members will lose access to it.`,
      deleteFolderWithItemsDesc: (name, n) =>
        `Delete project "${name}"? This project and its ${n} ${n === 1 ? 'canvas' : 'canvases'} will be permanently deleted and cannot be recovered.`,
      deleteFolderEmptyDesc: (name) =>
        `Delete project "${name}"? This action cannot be undone.`,
      deleteBatchCanvasesDesc: (n) =>
        `Delete ${n} selected ${n === 1 ? 'canvas' : 'canvases'}? All nodes, edges, and conversations inside will be permanently deleted.`,
      deleteCanvasDesc: (name) =>
        `Delete canvas "${name}"? All nodes, edges, and conversations inside will be permanently deleted.`,
    },
    toast: {
      dismiss: 'Dismiss notification',
    },
    auth: {
      backHome: 'Back to Home',
      brandTagline: 'Script, visuals, motion, and sound — orchestrated together on an infinite canvas.',
      brandPoints: [
        'Canvas-aware Agent connects scripts, keyframes, and character cards',
        'Direct node controls, brush inpainting, and lossless media trimming',
        'Encrypted personal API keys with granular team collaboration roles',
      ],
      loginTitle: 'Sign in to Lumen',
      registerTitle: 'Create Lumen Account',
      pendingSubtitle: 'Sign in to open your canvas and continue your prompt automatically',
      defaultSubtitle: 'Access your multimodal infinite canvas studio',
      pendingBannerTitle: 'Pending Prompt',
      attachmentTag: '[Reference]',
      tabLogin: 'Sign In',
      tabRegister: 'Register',
      nickname: 'Display Name',
      nicknamePlaceholder: 'Your name',
      username: 'Username',
      usernameRegisterPlaceholder: 'Letters and numbers only',
      usernameLoginPlaceholder: 'Enter username',
      usernameInvalidHint: 'Letters and numbers only, no spaces or symbols',
      password: 'Password',
      passwordRegisterPlaceholder: 'At least 6 characters',
      passwordLoginPlaceholder: 'Enter password',
      showPassword: 'Show password',
      hidePassword: 'Hide password',
      email: 'Email',
      phone: 'Phone',
      optional: 'Optional',
      errNicknameRequired: 'Display name is required',
      errUsernameInvalid: 'Letters and numbers only',
      errFallback: 'Request failed, please try again',
      btnLoginContinue: 'Sign in & Continue',
      btnLogin: 'Sign in',
      btnRegisterContinue: 'Register & Continue',
      btnRegister: 'Create Account',
    },
    canvas: {
      newChat: 'New Session',
      search: 'Find Node',
      assets: 'Library',
      canvasesSection: 'Canvases',
      reception: 'Agent',
      agentPanelToggle: 'Agent Panel',
      noThreads: 'No sessions yet',
      notLoggedIn: 'Guest',
      receptionEmptyDesc:
        'Describe your goal, @mention nodes, or mark a region — the Agent plans shots and generates text, images, video, and audio in parallel.',
      taskBoardTitle: 'Task Progress',
      autoLayout: 'Tidy Layout',
      nodeText: 'Text Node',
      nodeImage: 'Image Node',
      nodeVideo: 'Video Node',
      nodeAudio: 'Audio Node',
      directGenerating: 'Generating...',
    },
  },
};

export function useI18n() {
  const locale = usePreferencesStore((s) => s.locale);
  const setLocale = usePreferencesStore((s) => s.setLocale);
  return {
    locale,
    setLocale,
    t: MESSAGES[locale],
  };
}
