namespace Product {
CGImageRef agentIn, agentOut, petFrames[46];
constexpr int Panel=0x101b23, Edge=0x2c4850, Lilac=0xcdb4ff, Blue=0x9bc9ff, Gold=0xffcc91, Soft=0xc3d8dc;
void load() {
    agentIn=loadImage("product/agent-in");
    agentOut=loadImage("product/agent-out");
    for(int i=0;i<46;i++) petFrames[i]=loadImage("product/pet/"+to_string(i));
}
void image(CGImageRef img,double x,double y,double w,double a=1) {
    if(!img)return;
    double h=w*CGImageGetHeight(img)/CGImageGetWidth(img);
    begin(x,y+h);CGContextScaleCTM(C,1,-1);CGContextSetAlpha(C,clip(a));
    CGContextDrawImage(C,CGRectMake(0,0,w,h),img);end();
}
double enter(double at,double speed=.58){return out(at,at+speed);}
void intro(S chapter,S title,double at,int color=MINT) {
    double a=enter(at);
    tag(chapter,124,129,a,color);
    reveal(title,116,251,93,2,ICE,0,a,-1.);
}
void label(bool mock=true) {
    S text=mock?"情境演示":"产品界面 · 演示数据";
    dot(1523,1015,4,DIM,.74);
    txt(text,1543,1015,23,1,DIM,0,.85,1.5);
}
void pill(S name,double x,double y,double w,int col,double p=1) {
    box(x,y-23,w,46,col,.095*p,22);
    txt(name,x+w/2,y,25,2,col,.5,p);
}
void window(double x,double y,double w,double h,S title,int color,double a=1) {
    box(x-1,y-1,w+2,h+2,Edge,a,24);
    box(x,y,w,h,Panel,a,24);
    for(int i=0;i<3;i++)dot(x+30+i*19,y+38,4.8,i?0x58747a:color,.76*a);
    txt(title,x+92,y+39,30,2,ICE,0,a);
    line(x+1,y+75,x+w-1,y+75,1,Edge,a);
}
void cue(S name,S first,S second,double x,double y,double w,int color,double a) {
    if(a<=0)return;
    const double dy=27*(1-a);
    box(x,y+dy,w,151,0x1a2b35,.98*a,17);
    dot(x+24,y+34+dy,5,color,a);
    txt(name,x+42,y+36+dy,28,2,color,0,a);
    txt(first,x+25,y+86+dy,34,1,ICE,0,a);
    txt(second,x+25,y+126+dy,34,1,ICE,0,a);
}
void wave(double x,double y,double width,double height,int color,double a,double time){
    for(int i=0;i<55;i++){
        double h=height*(.11+.89*pow(abs(sin(i*.52+sin(i*.17)+time*8)),1.75));
        h*=.23+.77*sin(3.14159*i/54.);
        box(x+i*width/55.,y-h*.5,max(2.,width/110.),h,color,a,2.4);
    }
}
void open() {
    double a=enter(.12,.85);
    tag("CORTEX AGENT",124,301,a);
    reveal("从一句话",115,480,151,2,ICE,0,a,-3.);
    reveal("开始。",113,666,151,2,ICE,0,enter(.59),-3.);
}
void task() {
    double a=enter(4.28), zoom=ss(5.21,6.49), submit=ss(9.52,9.81);
    double w=lerp(1165.,2030.,zoom), scale=w/1140., cx=lerp(570.,812.,zoom);
    double cy=lerp(356.,615.,zoom);
    begin(990,lerp(651.,663.,zoom)+60*(1-a),.96+.04*a);
    CGContextTranslateCTM(C,-cx*scale,-cy*scale);
    cliprect(0,0,1140*scale,700*scale,20);
    image(agentIn,0,0,w,a*.88);
    end();
    box(0,0,1920,312,0x0a1318,.94);
    intro("AGENT 模式","一次许愿。",4.);
    double p=enter(5.35)*ss(10.,9.78);
    window(275,507,1370,268,"交给 Cortex",MINT,p);
    txt("明天要开评审，帮我比较两套上线方案，",335,629,50,2,ICE,0,p);
    txt("给我一页建议。",335,704,50,2,ICE,0,p);
    pill("发送",1450,702,140,submit>.5?MINT:Blue,p);
    pointer(1673-133*submit,820-112*submit,.85,submit);
    label(false);
}
void roles(bool prompts) {
    const double at=prompts?16.:10.;
    intro(prompts?"角色提示词编排":"AGENT 模式",prompts?"每个 AI 都有自己的特点。":"让 AI 管理 AI。",at,prompts?Blue:MINT);
    S names[]={"总指挥","资料主管","审查专家"};
    S slogans[]={"统筹目标与验收","拆解问题并核对资料","找反例和遗漏"};
    S quotes[]={"「条件没达标，退回补证。」","「每个判断都标明出处。」","「先找一个会翻车的情形。」"};
    int colors[]={MINT,Blue,Lilac};
    for(int i=0;i<3;i++){
        double a=enter(at+.22+i*.31);
        double x=125+i*570, y=438+(1-a)*92;
        box(x,y,530,397,Panel,a*.98,25);
        box(x+1,y+1,528,92,colors[i],a*.09,23);
        dot(x+39,y+51,8,colors[i],a);
        txt(names[i],x+68,y+48,52,2,ICE,0,a);
        txt(slogans[i],x+38,y+169,39,1,Soft,0,a);
        line(x+38,y+223,x+492,y+223,1,Edge,a);
        txt(prompts?"提示词片段":"任务分工",x+38,y+271,27,2,colors[i],0,a);
        txt(prompts?quotes[i]:(i==0?"确定比较维度与交付形式":i==1?"对照全量与分批上线":"核查回滚触发条件"),x+36,y+335,33,2,ICE,0,a);
    }
    label();
}
void deliver() {
    intro("AGENT 模式","交付一页可用的建议。",20.);
    double a=enter(20.);
    window(125,362,670,507,"上线方案评审",MINT,a);
    txt("推荐方案 B",170,540,68,2,ICE,0,a);
    txt("先放 5% 流量，再按指标扩大。",170,644,36,1,Soft,0,a);
    txt("验收与回滚条件一并交付。",170,713,36,1,MINT,0,a);
    begin(865,337);cliprect(0,0,940,565,20);
    image(agentOut,-175,-40,1160,a);end();
    label(false);
}
void memory() {
    intro("长期记忆","换个会话，接着做。",23.);
    double a=enter(23.35);
    window(123,390,675,494,"新会话",MINT,a);
    txt("「接着做明天的评审。」",162,574,44,2,ICE,0,a);
    txt("已读取相关状态和未完成交接",161,747,36,1,MINT,0,a);
    const S keys[]={"事件记忆","当前状态","协作交接"};
    const S raw[]={"上次已完成方案对比","交付格式更新为一页 PDF","下一步：核对回滚演示"};
    for(int i=0;i<3;i++){
        double p=enter(23.55+i*.54);
        double y=385+i*172;
        box(885,y+32*(1-p),910,148,Panel,.97*p,19);
        txt(keys[i],926,y+42+32*(1-p),31,2,i==1?Blue:MINT,0,p);
        txt(raw[i],924,y+99+32*(1-p),49,2,ICE,0,p);
    }
    txt("保留来源，优先读取当前有效的约定。",886,932,37,1,Soft,0,enter(26.1));
    label();
}
void publicChat() {
    intro("RISK 模式","让不同模型公开讨论。",30.,Lilac);
    double a=enter(30.2);
    window(125,370,1668,594,"公共聊天板",Lilac,a);
    pill("本次参与者可见",1470,409,285,Lilac,a);
    cue("资料主管  ·  DeepSeek","分批上线影响范围更小。","我建议先跑 5% 流量。",168,486,512,Blue,enter(30.6));
    cue("审查专家  ·  Qwen","触发回滚以后，","在途订单怎么处理？",705,588,510,Lilac,enter(32.65));
    cue("总指挥  ·  Gemini","先核对演示和订单流程。","明天评审前补齐这个缺口。",1240,725,516,MINT,enter(34.45));
    label();
}
void privateChat() {
    intro("RISK 模式","也能两两私聊。",36.,Lilac);
    double a=enter(36.16);
    window(125,373,555,570,"公共聊天板",Blue,.94*a);
    txt("回滚路径需要复核",170,530,38,2,ICE,0,a);
    txt("等待独立证据",170,644,31,1,DIM,0,a);
    pill("公开讨论继续",166,814,232,Blue,a);
    line(683,658,747,658,2,Lilac,.6*a);
    window(749,373,1043,570,"私聊观察窗  ·  DeepSeek ↔ Qwen",Lilac,a);
    cue("审查专家  ·  Qwen","演示只覆盖空载。","能核对有在途订单时的回退吗？",786,483,750,Lilac,enter(36.6));
    cue("资料主管  ·  DeepSeek","我找到回滚预案了。","预案要求先停止放量，再排空队列。",965,657,784,Blue,enter(38.3));
    txt("参与双方可见 · 授权用户只读旁观",786,867,31,1,Soft,0,enter(38.5));
    label();
}
void riskResult() {
    intro("RISK 模式","讨论收束成一份答复。",42.,Lilac);
    double a=enter(42.3);
    window(229,385,1465,548,"总指挥  ·  正式答复",MINT,a);
    txt("推荐先小流量上线。",308,564,73,2,ICE,0,a);
    txt("发现异常时，停止放量 → 排空队列 → 再回滚。",308,711,51,2,MINT,0,enter(42.74));
    txt("回滚条件更新自本轮核实的预案。",310,812,36,1,Soft,0,enter(43.2));
    label();
}
void petBody(double at,double x,double y,double w) {
    double a=enter(at,.7);
    int j=(int((T-47.)*11.)%76+76)%76;
    j=j>=46?max(0,76-j-1):j;
    double motion=sin((T-at)*1.74)*8.;
    image(petFrames[j],x,y+(1-a)*65+motion,w,a);
}
void pet() {
    const double at=T<54.?47.:T<60.?54.:60.;
    intro("LIVE2D 桌宠",T<54.?"它会主动来找你。":T<60.?"动作和表情，都有回应。":"它也会开口说话。",at,Gold);
    double a=enter(at+.13);
    petBody(47.,1090,235,696);
    if(T<54.){
        window(125,373,981,550,"桌宠 · 主动探索",Gold,a);
        const double video=enter(47.46), file=enter(48.13);
        box(158,478,430,240,0x1e303b,.91*video,16);
        txt("发布演示.mp4",181,516,28,2,ICE,0,video);
        box(181,550,382,99,0x101c27,video,8);
        txt("上线控制台",202,575,23,1,Soft,0,video);
        pill("回滚",392,618,145,Gold,video);
        line(187,677,553,677,3,Edge,video);
        double cursor=187+171*ss(47.75,49.2);
        line(187,677,cursor,677,3,Gold,video);
        dot(cursor,677,6,Gold,video);
        txt("00:18",551,697,18,5,Soft,1,video);
        box(614,478,455,240,0x1e303b,.91*file,16);
        txt("评审笔记.md",638,516,28,2,ICE,0,file);
        txt("上线演示",638,574,28,2,Soft,0,file);
        txt("第 3 页 · 回滚入口",638,635,35,2,Gold,0,file);
        const double popup=enter(50.23);
        box(156,749+25*(1-popup),919,141,0x143936,.98*popup,17);
        txt("桌宠弹窗",181,784+25*(1-popup),26,2,MINT,0,popup);
        txt("我发现了回滚按钮，在第三页。",180,841+25*(1-popup),43,2,ICE,0,popup);
    } else if(T<60.){
        window(125,376,966,529,"桌宠会话",Gold,a);
        txt("「回滚检查补上啦！」",168,559,54,2,ICE,0,a);
        txt("👍",170,722,102,1,Gold,0,enter(55.5));
        txt("会话表情包",304,721,42,2,Gold,0,enter(55.5));
        pill("模型触发 · 动作 / 表情",1024,869,475,Gold,enter(56.1));
    } else {
        window(125,377,958,534,"桌宠发来语音",Gold,a);
        pill("语音消息",166,537,198,Gold,a);
        wave(172,640,755,98,MINT,enter(60.5),T);
        txt("「要不，我给你指一下？」",167,765,50,2,ICE,0,enter(61.12));
    }
    label();
}
void folder() {
    intro("桌面操作 · SKYDIVE","和 AI 说话，操作你的电脑。",66.,Blue);
    double a=enter(66.15);
    window(120,347,1678,605,"评审资料",Blue,a);
    box(140,442,376,477,0x172831,a,16);
    txt("工作区",172,506,32,1,DIM,0,a);
    txt("评审资料",172,582,40,2,ICE,0,a);
    line(539,443,539,908,1,Edge,a);
    const bool opened=T>=73.25;
    if(opened){
        double p=enter(73.25), q=enter(79.18);
        box(585,456,1158,448,0xe6f1ed,p,18);
        txt("上线建议.pdf",630,531,42,2,0x204449,0,p);
        txt("推荐分批上线",626,651,75,2,0x142d35,0,p);
        txt("先放 5% 流量，异常时暂停放量、排空队列再回滚。",631,782,38,1,0x204449,0,p);
        box(1374,837,316,47,0x1a383a,q,17);
        txt("Esc  已暂停",1532,861,31,2,ICE,.5,q);
    } else {
        txt("「打开评审资料，把上线建议找出来。」",591,534,49,2,ICE,0,a);
        double select=enter(71.4);
        box(584,657,1116,145,0x24414d,.32+.65*select,17);
        box(625,688,60,80,Blue,a*.69,8);
        txt("PDF",656,724,21,6,Panel,.5,a);
        txt("上线建议.pdf",721,724,48,2,ICE,0,a);
        double move=ss(69.75,71.76);
        pointer(lerp(1470.,1005.,move),lerp(485.,720.,move),1.28,enter(68.9),ICE);
        double c=env(71.65,72.41,.22);
        dot(1006,722,56+65*ss(71.66,72.41),MINT,.22*c);
    }
    label();
}
void close() {
    double a=enter(82.03,.88);
    reveal("Cortex Agent",960,557,128,3,ICE,.5,a,-4.);
    reveal("从一句话开始。",986,704,55,2,Soft,.5,a,3.);
    txt("github.com/15087312/cortex_agent",960,914,34,5,MINT,.5,enter(82.73),.7);
}
void draw() {
    if(T<4.)open();
    else if(T<10.)task();
    else if(T<20.)roles(T>=16.);
    else if(T<23.)deliver();
    else if(T<30.)memory();
    else if(T<36.)publicChat();
    else if(T<42.)privateChat();
    else if(T<47.)riskResult();
    else if(T<66.)pet();
    else if(T<81.)folder();
    else close();
}
}
