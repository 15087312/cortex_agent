namespace CoreCut {
constexpr int Ink = 0x11292c;
constexpr int Muted = 0x3e5b5e;
constexpr int Green = 0x00614b;
constexpr int Amber = 0xffc58a;

void arrow(double x, double y, double length, int color, double a) {
    line(x,y,x+length,y,2.4,color,a);
    line(x+length-11,y-10,x+length,y,2.4,color,a);
    line(x+length-11,y+10,x+length,y,2.4,color,a);
}

void opening(bool vertical) {
    const double x=vertical?86:135, y=vertical?484:525;
    const double a=out(.06,.68);
    tag("CORTEX AGENT  /  模拟发送场景",x,y-205,a);
    reveal("发送已受理。",x-5,y,vertical?110:121,2,ICE,0,a);
    const double b=out(2.,2.52);
    reveal("回执还没落盘。",x,y+151,vertical?62:67,2,DIM,0,b);
    double tx=vertical?540:1405, ty=vertical?1390:563;
    double stage=out(.38,1.10);
    begin(tx,ty,.83+.17*stage);
    box(-266,-115,532,230,0x153034,.92*stage,24);
    line(-220,6,220,6,1,DIM,.25*stage);
    dot(-216,-51,7,MINT,stage);
    txt("外部服务", -191,-51,37,2,ICE,0,stage);
    txt("已受理",218,-51,30,1,MINT,1,stage);
    txt("本地回执", -223,62,37,2,ICE,0,stage);
    txt("待写入",218,62,30,1,Amber,1,stage);
    end();
}

void question(bool vertical) {
    const double x=vertical?540:960, y=vertical?960:540;
    double a=out(4.08,4.52)*ss(7.76,7.44);
    txt("进程崩溃",x,y-187,vertical?37:34,2,ORANGE,.5,a,4);
    if(vertical) {
        reveal("重启后，",x+28,y-24,111,2,ICE,.5,a);
        reveal("该再发一次吗？",x+29,y+120,95,2,ICE,.5,a);
    } else {
        reveal("重启后，该再发一次吗？",x+55,y,106,2,ICE,.5,a);
    }
}

void introduction(bool vertical) {
    const double x=vertical?540:132, y=vertical?427:509;
    const double align=vertical?.5:0;
    double a=out(8.82,9.44)*ss(11.98,11.67);
    reveal("Cortex Agent",x,y,vertical?128:135,3,ICE,align,a,-4.);
    reveal("面向长任务的多智能体运行时",x+4,y+(vertical?147:155),vertical?48:46,1,DIM,align,a,1.7);
}

void orchestration(bool vertical) {
    const double x=vertical?86:140, y=vertical?354:362;
    double a=out(12.13,12.69)*ss(15.99,15.77);
    tag("多智能体编排",x,y-120,a);
    reveal("按角色分工。",x-5,y,vertical?99:102,2,ICE,0,a);
    S names[]={"总指挥","主管","专家"};
    S verbs[]={"明确目标","拆解并验收","按各自上下文执行"};
    for(int i=0;i<3;i++){
        double r=out(12.60+.21*i,13.07+.21*i)*a;
        double yy=y+165+i*89;
        txt(names[i],x,yy,vertical?47:44,2,ICE,0,r);
        line(x+175,yy,x+220,yy,2,MINT,r*.75);
        txt(verbs[i],x+255,yy,vertical?45:42,1,DIM,0,r);
    }
}

void memory(bool vertical) {
    const double x=vertical?86:140, y=vertical?402:425;
    double a=out(16.08,16.57)*ss(21.99,21.73);
    tag("三层记忆",x,y-135,a);
    reveal("新会话接着做。",x-6,y,vertical?96:98,2,ICE,0,a);
    if(!vertical) {
        reveal("沿用最新约定，",x,y+149,49,1,DIM,0,a);
        reveal("直接接手未完事项。",x,y+222,49,1,DIM,0,a);
    }
    const double left=vertical?85:978, top=vertical?664:236;
    const double width=vertical?910:806, height=vertical?204:179;
    const S layers[]={"事件","当前状态","协作交接"};
    const S details[]={"交付说明已审核","最新格式改为 PDF","待核对发送回执"};
    const S english[]={"EVENT","STATE","HANDOFF"};
    for(int i=0;i<3;i++){
        double item=out(16.39+.29*i,17.05+.29*i)*a;
        double yy=top+i*(height+27)+(1.-item)*40;
        int accent=i==0?0x87c9ff:(i==1?MINT:Amber);
        box(left,yy,width,height,0x143032,item*.92,20);
        box(left+30,yy+40,4,height-80,accent,item,2);
        txt(layers[i],left+58,yy+49,34,2,accent,0,item);
        txt(english[i],left+width-36,yy+49,21,5,DIM,1,item,1.2);
        txt(details[i],left+55,yy+height-60,vertical?57:48,2,ICE,0,item);
    }
    txt("按权限读取状态，按项目接续交接",vertical?85:982,vertical?1452:934,vertical?34:29,1,DIM,0,a);
}

void context(bool vertical) {
    double a=out(22.13,22.69)*ss(25.99,25.79);
    double b=out(23.40,24.04)*a;
    const double x=vertical?86:141, y=vertical?365:370;
    tag("上下文工程",x,y-125,a);
    reveal("工具按需加载。",x-5,y,vertical?95:90,2,ICE,0,a);
    const double n=vertical?151:142;
    txt("145",x-7,y+209,n,3,ICE,0,a,-3.);
    arrow(x+314,y+209,104,MINT,b);
    txt("22",x+471,y+209,n,3,MINT,0,b,-3.);
    txt("离线 v2 · 全量工具 → 默认核心工具",x,y+349,vertical?36:31,1,DIM,0,b);
    txt("其余工具和 SKILL.md 按需发现",x,y+415,vertical?34:32,1,ICE,0,b);
}

void recover(bool vertical) {
    const double x=vertical?86:137, y=vertical?398:371;
    double a=out(26.06,26.64)*ss(29.99,29.77);
    tag("执行恢复",x,y-132,a);
    reveal("先核对回执。",x-5,y,vertical?105:103,2,ICE,0,a);
    if(!vertical) {
        txt("重启后用同一个操作 ID",x,y+170,44,1,DIM,0,a);
        txt("向外部服务查询受理结果。",x,y+244,44,1,DIM,0,a);
    }
    const double rx=vertical?85:1008, top=vertical?750:218;
    const double width=vertical?910:770, height=vertical?238:191;
    const double b=out(26.44,26.94)*a, c=out(27.88,28.5)*a;
    box(rx,top,width,height,0x203031,b,24);
    txt("已登记操作  /  OP-087",rx+38,top+55,27,5,DIM,0,b,1.1);
    txt("本地回执缺失",rx+36,top+139,vertical?60:54,2,ICE,0,b);
    const double next=top+height+203, cx=rx+width*.5, from=top+height+18;
    line(cx,from,cx,lerp(from,next-18,out(26.9,27.7)),3,MINT,b);
    for(int i=0;i<3;i++) {
        const double travel=clip((T-26.97-i*.23)/.77);
        dot(cx,lerp(from,next-21,travel),6,MINT,env(26.97+i*.23,27.74+i*.23,.11)*a);
    }
    txt("查询受理状态",cx+34,(from+next)*.5,33,1,DIM,0,out(27.2,27.7)*a);
    box(rx,next,width,height,0x103b32,c,24);
    txt("EXTERNAL SERVICE",rx+38,next+55,26,5,MINT,0,c,1.6);
    txt("已受理，补记原回执",rx+36,next+139,vertical?60:54,2,MINT,0,c);
    if(vertical)txt("按同一个操作 ID 查询",rx,top-117,44,1,DIM,0,b);
}

void decision(bool vertical) {
    const double x=vertical?88:196, y=vertical?363:280;
    double a=out(30.06,30.56)*ss(35.92,35.65);
    tag("回执核对结果",x,y-113,a);
    reveal(vertical?"结果决定下一步。":"执行层决定是否再发。",x-6,y,vertical?83:97,2,ICE,0,a);
    const S labels[]={"已受理","明确未受理","结果未知"};
    const S action[]={"补记回执，不再发送","按当前授权决定能否重试","暂停，等结果可核实"};
    const int accent[]={MINT,0xa9d2fa,Amber};
    const double width=vertical?901:1528;
    for(int i=0;i<3;i++){
        const double b=out(30.49+i*.73,31.0+i*.73)*a;
        const double yy=y+(vertical?225:189)+i*(vertical?253:126);
        const double focus=.18+.49*ss(30.4+i*.73,31.2+i*.73);
        box(x,yy,width,vertical?216:102,0x152d2d,b*focus,19);
        dot(x+26,yy+(vertical?55:51),5.5,accent[i],b);
        txt(labels[i],x+55,yy+(vertical?55:51),vertical?55:48,2,accent[i],0,b);
        if(!vertical)arrow(x+413,yy+51,67,DIM,b*.84);
        txt(action[i],x+(vertical?54:566),yy+(vertical?145:51),vertical?48:48,1,ICE,0,b);
    }
}

void evidence(bool vertical, bool memoryTest) {
    const double start=memoryTest?40.:36., end=memoryTest?44.:40.;
    const double x=vertical?87:139, y=vertical?375:322;
    double a=out(start+.03,start+.43)*ss(end,end-.12);
    tag(memoryTest?"记忆对照实验":"CORTEXBENCH",x,y-126,a,Green);
    reveal(memoryTest?"跨会话任务成功数":"恢复用例全部通过。",x-4,y,vertical?77:86,2,Ink,0,a);
    if(memoryTest){
        const double items[]={x,vertical?x+455:950.};
        S nums[]={"0 / 24","20 / 24"}, labels[]={"记忆关闭","记忆开启"};
        for(int i=0;i<2;i++){
            double b=out(40.50+.32*i,41.02+.32*i)*a;
            txt(labels[i],items[i],y+(vertical?259:175),vertical?42:42,2,i?Green:Muted,0,b);
            txt(nums[i],items[i]-4,y+(vertical?419:338),vertical?108:159,3,i?Green:Ink,0,b,-3.);
            box(items[i],y+(vertical?540:480),vertical?371:610,10,Ink,.13*b,5);
            if(i)box(items[i],y+(vertical?540:480),(vertical?371:610)*out(40.89,41.42)*20./24.,10,Green,b,5);
        }
        txt("本地 Qwen 配对实验 · 两组均不注入旧对话",x,vertical?1305:924,vertical?33:30,1,Muted,0,a);
    } else {
        txt("24 / 24",x-9,y+(vertical?276:284),vertical?226:251,3,Green,0,a,-10.);
        if(vertical){
            txt("0 次重复生效",x,y+550,58,2,Ink,0,a);
            txt("0 次撤权后发送",x,y+662,58,2,Ink,0,a);
        } else {
            txt("0 次重复生效",1100,y+178,56,2,Ink,0,a);
            txt("0 次撤权后发送",1100,y+320,56,2,Ink,0,a);
        }
        txt("12 项恢复决策 + 12 次进程崩溃演练 · 模拟外部服务",
            x,vertical?1327:924,vertical?33:30,1,Muted,0,a);
    }
}

void ending(bool vertical) {
    const double x=vertical?540:960, y=vertical?953:561;
    double a=out(44.08,44.82);
    reveal("Cortex Agent",x,y,vertical?129:129,3,ICE,.5,a,-4.);
    reveal("任务能接续，操作有据可查。",x+25,y+(vertical?163:151),vertical?51:52,1,0xb6dbd5,.5,a,1.);
    txt("github.com/15087312/cortex_agent",x,y+(vertical?490:349),
        vertical?38:32,5,MINT,.5,out(44.73,45.21),.8);
}

void draw(bool vertical) {
    if(T<4.)opening(vertical);
    else if(T<8.)question(vertical);
    else if(T<12.)introduction(vertical);
    else if(T<16.)orchestration(vertical);
    else if(T<22.)memory(vertical);
    else if(T<26.)context(vertical);
    else if(T<30.)recover(vertical);
    else if(T<36.)decision(vertical);
    else if(T<44.)evidence(vertical,T>=40.);
    else ending(vertical);
}
}
