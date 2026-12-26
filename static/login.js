const $=id=>document.getElementById(id);
const stage=$("stage"),form=$("f"),button=$("go"),back=$("back"),front=$("front");
const bg=back.getContext("2d"),fg=front.getContext("2d");
const still=matchMedia("(prefers-reduced-motion: reduce)").matches;
const TAU=Math.PI*2,clamp=p=>Math.max(0,Math.min(1,p)),lerp=(a,b,p)=>a+(b-a)*p;
const ease=p=>p<.5?4*p*p*p:1-Math.pow(-2*p+2,3)/2;
const born=performance.now();
let scale=1,ox=0,oy=0,mode="idle",since=performance.now(),wrong=0,hit=-1e4,lockEnd=0,bits=[],swayX=0,swayY=0,mouse={x:180,y:400};

function resize(){
  scale=Math.min(1.15,innerWidth/370,innerHeight/630);
  stage.style.transform=`scale(${scale})`;
  ox=innerWidth/2-180*scale;oy=innerHeight/2-310*scale;
  for(const c of[back,front]){c.width=innerWidth*devicePixelRatio;c.height=innerHeight*devicePixelRatio}
}
addEventListener("resize",resize);resize();
addEventListener("pointermove",e=>mouse={x:(e.clientX-ox)/scale,y:(e.clientY-oy)/scale});
const setMode=m=>{mode=m;since=performance.now();stage.classList.toggle("off",m==="broken"||m==="open")};

function box(c,x,y,w,h,r,fill){c.beginPath();c.roundRect(x,y,w,h,r);c.fillStyle=fill;c.fill()}
function grad(c,x0,x1,cols){const g=c.createLinearGradient(x0,0,x1,0);cols.forEach((k,i)=>g.addColorStop(i/(cols.length-1),k));return g}
function oval(c,x,y,rx,ry,fill,line){c.beginPath();c.ellipse(x,y,rx,ry,0,0,TAU);if(fill){c.fillStyle=fill;c.fill()}if(line){c.strokeStyle=line;c.lineWidth=2;c.stroke()}}

// The agent: a rotor drone with a visor. "shy" hides its eyes while a password is typed.
function agent(c,x,y,s,t,colour,mood,shy){
  c.save();c.translate(x,y);c.scale(s,s);
  for(const d of[-1,1]){
    c.strokeStyle="#1677D2";c.lineWidth=8;c.lineCap="round";c.lineJoin="round";c.beginPath();c.moveTo(d*30,-4);c.quadraticCurveTo(d*48,-8,d*60,-30);c.quadraticCurveTo(d*72,-42,d*88,-34);c.stroke();
    c.strokeStyle="#38BDF8";c.lineWidth=4;c.beginPath();c.moveTo(d*58,-29);c.quadraticCurveTo(d*73,-47,d*91,-39);c.stroke();
    oval(c,d*78,-39,23,6,"#1677D2","#BAE6FD");
    const w=24*Math.abs(Math.cos(t/45+d));oval(c,d*78,-39,w+3,3,"#E0F2FE");
    box(c,d*75-5,-42,10,14,4,"#1677D2");
  }
  box(c,-42,-42,84,72,32,grad(c,-42,42,["#EAF4FF","#DCEBFA","#94A3B8"]));
  box(c,-32,-28,64,38,19,"#10243D");
  c.shadowColor=colour;c.shadowBlur=0;c.strokeStyle=c.fillStyle="#38BDF8";c.lineWidth=3.5;
  const dx=Math.max(-6,Math.min(6,(mouse.x-x)/20)),dy=Math.max(-4,Math.min(5,(mouse.y-y)/40)),blink=t%3600<120;
  for(const d of[-1,1]){
    c.beginPath();
    if(mood==="happy"){c.arc(d*12,-7,6,Math.PI,TAU);c.stroke()}
    else if(mood==="sad"){c.moveTo(d*7,-13);c.lineTo(d*17,-5);c.moveTo(d*17,-13);c.lineTo(d*7,-5);c.stroke()}
    else if(mood==="angry"){
      c.strokeStyle=c.fillStyle="#EF4444";c.ellipse(d*12,-6,5,4,0,0,TAU);c.fill();
      c.beginPath();c.moveTo(d*21,-21);c.lineTo(d*5,-12);c.stroke();
    }
    else if(shy){c.arc(d*12,-12,7,.15*Math.PI,.85*Math.PI);c.stroke()}
    else{c.ellipse(d*12+dx,-9+dy,5,blink?1:7,0,0,TAU);c.fill()}
  }
  c.shadowBlur=0;
  oval(c,0,20,7,7,"#38BDF8");
  c.restore();
}

function rope(c,x1,y1,x2,y2,sag){
  c.save();c.lineCap="round";
  const path=()=>{c.beginPath();c.moveTo(x1,y1);c.quadraticCurveTo((x1+x2)/2+sag,(y1+y2)/2+Math.abs(sag),x2,y2);c.stroke()};
  c.strokeStyle="#1D4ED8";c.lineWidth=7;path();
  c.strokeStyle="#64748B";c.lineWidth=5;path();
  c.strokeStyle="#CBD5E1";c.lineWidth=5;c.lineCap="butt";c.setLineDash([3,5]);path();
  c.restore();
  oval(c,x2,y2+3,6,6,null,"#F3F4F6");
}

function database(c,glow,lit){
  const x=180,w=132;
  c.save();c.shadowColor=glow;c.shadowBlur=0;
  for(let i=2;i>=0;i--){
    const y=252+i*94,colour=i<lit?"#64748B":glow;
    c.beginPath();c.ellipse(x,y,w,27,0,Math.PI,0,true);c.lineTo(x+w,y+86);c.ellipse(x,y+86,w,27,0,0,Math.PI);c.closePath();
    c.fillStyle=grad(c,x-w,x+w,["#1E3A8A","#475569","#1E3A8A"]);c.fill();c.shadowBlur=0;
    c.strokeStyle=colour;c.lineWidth=2;c.stroke();
    oval(c,x,y,w,27,"#1D4ED8",colour);
    for(let j=0;j<3;j++)oval(c,x-w+9,y+40+j*13,3,3,colour);
  }
  c.restore();
}

const cracks=[[[96,232],[112,270],[92,300],[118,338],[88,370],[100,420]],[[268,236],[246,282],[284,318],[256,370],[290,424],[262,470]],[[60,440],[104,452],[126,488],[170,478],[190,530]]];
function drawCracks(c,p){
  c.save();c.translate(swayX,swayY);c.shadowColor="#ff4d4d";c.shadowBlur=0;c.strokeStyle="#ff8080";c.lineWidth=2.5;c.lineJoin="round";
  cracks.slice(0,wrong).forEach((pts,i)=>{
    const n=(i===wrong-1?p:1)*(pts.length-1);c.beginPath();c.moveTo(...pts[0]);
    for(let k=1;k<=Math.ceil(n);k++){const f=Math.min(1,n-k+1);c.lineTo(lerp(pts[k-1][0],pts[k][0],f),lerp(pts[k-1][1],pts[k][1],f))}
    c.stroke();
  });
  c.restore();
}
const chip=(x,y,vx,vy,w,h,colour)=>bits.push({x,y,vx,vy,w,h,colour,a:0,va:Math.random()*.2-.1});
function drawBits(c){
  for(const b of bits){b.vy+=.35;b.x+=b.vx;b.y+=b.vy;b.a+=b.va;c.save();c.translate(b.x,b.y);c.rotate(b.a);box(c,-b.w/2,-b.h/2,b.w,b.h,4,b.colour);c.restore()}
  bits=bits.filter(b=>b.y<900);
}

// Lockout: five drones orbit and 3D-print the database back, one stage every 6 s.
const colours=["#60A5FA","#64748B","#94A3B8","#CBD5E1","#64748B"];
const stages=["Collecting the pieces","Restoring the tables","Rebuilding the indexes","Checking the records","Locking it securely"];
const shards=Array.from({length:60},(_,i)=>({a:i*2.4,r:150+(i*37)%110,o:(i*0.137)%1,c:colours[i%5]}));
function tower(c,line,solid){
  for(let i=2;i>=0;i--){
    const y=278+i*80;
    c.beginPath();c.ellipse(180,y,112,22,0,Math.PI,0,true);c.lineTo(292,y+72);c.ellipse(180,y+72,112,22,0,0,Math.PI);c.closePath();
    if(solid){c.fillStyle=grad(c,68,292,["#1E3A8A","#475569","#1E3A8A"]);c.fill()}
    c.strokeStyle=line;c.lineWidth=2;c.stroke();
    oval(c,180,y,112,22,solid?"#1D4ED8":null,line);
    if(solid)for(let j=0;j<3;j++)oval(c,80,y+34+j*12,3,3,(performance.now()/250+i+j|0)%3?"#60A5FA":"#60A5FA");
  }
}
function rebuild(c,t){
  const left=Math.max(0,(lockEnd-Date.now())/1000),done=30-left,p=clamp(done/30);
  const stage=Math.min(4,done/6|0),colour=colours[stage],level=524-p*270;
  c.textAlign="center";
  const drones=colours.map((k,i)=>{const a=t/1100+i*TAU/5;return{k,i,a,x:180+Math.cos(a)*152,y:level-42+Math.sin(a)*34,z:Math.sin(a)}});
  const draw=d=>{
    const tx=180+Math.cos(d.a)*112,ty=level+Math.sin(d.a)*22;
    c.save();c.strokeStyle=d.k;c.shadowColor=d.k;c.shadowBlur=0;c.lineWidth=2.5;c.globalAlpha=.65+.35*Math.sin(t/60+d.i);
    c.beginPath();c.moveTo(d.x,d.y+10);c.lineTo(tx,ty);c.stroke();oval(c,tx,ty,4,4,"#F3F4F6");c.restore();
    agent(c,d.x,d.y,.36+d.z*.07,t+d.i*400,d.k,"",false);
  };
  drones.filter(d=>d.z<0).forEach(draw);
  // ghost outline above the print line, solid database below it
  c.save();c.setLineDash([4,6]);c.globalAlpha=.35;tower(c,"#CBD5E1",false);c.restore();
  c.save();c.beginPath();c.rect(0,level,360,700);c.clip();tower(c,"#60A5FA",true);c.restore();
  c.save();c.shadowColor=colour;c.shadowBlur=0;oval(c,180,level,112,22,colour+"22",colour);c.restore();
  // fragments spiral into the print line
  for(const s of shards){
    const k=(t/2600+s.o)%1,r=s.r*(1-k),a=s.a+k*3;
    c.save();c.globalAlpha=Math.sin(k*Math.PI);c.translate(180+Math.cos(a)*(r+112*k),level+Math.sin(a)*(r*.45+22*k));c.rotate(a*2);box(c,-4,-4,8,8,2,s.c);c.restore();
  }
  drones.filter(d=>d.z>=0).forEach(draw);
  // countdown ring
  c.lineCap="round";c.lineWidth=8;c.strokeStyle="#94A3B833";c.beginPath();c.arc(180,128,46,0,TAU);c.stroke();
  c.save();c.shadowColor=colour;c.shadowBlur=0;c.strokeStyle=colour;c.beginPath();c.arc(180,128,46,-Math.PI/2,-Math.PI/2+TAU*Math.max(.005,p));c.stroke();c.restore();
  c.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--text").trim();c.font="700 34px Segoe UI,system-ui";c.fillText(Math.ceil(left),180,139);
  c.font="600 17px Segoe UI,system-ui";c.fillText(stages[stage],180,207);
  for(let i=0;i<5;i++)box(c,122+i*24,218,20,5,3,i<stage?colours[i]:i===stage&&t/300%2<1?colours[i]:"#94A3B855");

  if(left<=0){
    try{sessionStorage.removeItem("datamind-lock")}catch{}
    wrong=0;hit=-1e4;setMode("idle");button.disabled=false;$("p").value="";$("msg").textContent="Database restored. You have 3 new tries.";$("p").focus();
  }
}

// Success (3 s): disks light up, the data swirls into a ring, the ring opens into the app.
const dots=Array.from({length:150},(_,i)=>({x:60+Math.random()*240,y:250+Math.random()*260,a:i/150*TAU,c:colours[i%5]}));
function portal(c,e){
  const fly=ease(clamp((e-800)/900)),open=ease(clamp((e-1800)/1100)),far=Math.hypot(innerWidth,innerHeight)/scale;
  const r=100+open*far,spin=e/380;
  if(e>800){
    for(const d of dots){
      const x=lerp(d.x,180+Math.cos(d.a+spin)*r,fly),y=lerp(d.y,360+Math.sin(d.a+spin)*r,fly);
      c.shadowColor=d.c;c.shadowBlur=0;oval(c,x,y,2.6+open*3,2.6+open*3,d.c);
    }
    c.shadowBlur=0;
  }
  if(e>1500){
    const g=c.createRadialGradient(180,360,0,180,360,r);g.addColorStop(0,"#0F172A");g.addColorStop(.85,"#0F172A");g.addColorStop(1,"#60A5FA");
    c.globalAlpha=clamp((e-1500)/300);oval(c,180,360,r,r,g);c.globalAlpha=1;
  }
  if(e>1400){
    c.strokeStyle="#60A5FA";c.lineWidth=9;c.lineCap=c.lineJoin="round";const k=clamp((e-1400)/450);
    c.beginPath();c.moveTo(146,362);c.lineTo(146+24*Math.min(1,k*2),362+22*Math.min(1,k*2));
    if(k>.5)c.lineTo(170+46*(k-.5)*2,384-48*(k-.5)*2);c.stroke();
  }
}

function platform(c,t){
  c.save();c.shadowColor="#60A5FA";c.shadowBlur=0;c.lineWidth=2;c.strokeStyle="#60A5FA";
  [[150,26,1],[172,33,-1],[118,19,1]].forEach(([rx,ry,d],i)=>{
    c.globalAlpha=.55-i*.12;c.setLineDash([28,14]);c.lineDashOffset=d*t/40;c.beginPath();c.ellipse(180,542,rx,ry,0,0,TAU);c.stroke();
  });
  c.restore();
}
function shockwave(c,e){
  const p=e/900;c.save();c.globalAlpha=1-p;c.strokeStyle="#64748B";c.lineWidth=10*(1-p)+1;c.shadowColor="#64748B";c.shadowBlur=0;
  c.beginPath();c.arc(180,380,40+p*330,0,TAU);c.stroke();c.restore();
}
// Correct password (2 s): the database layers open into tables, then we zoom into one.
function explore(c,e){
  const css=getComputedStyle(document.documentElement),v=n=>css.getPropertyValue(n).trim();
  const open=ease(clamp(e/600)),show=ease(clamp((e-500)/600)),zoom=ease(clamp((e-1350)/600));
  c.save();c.translate(180,400);c.scale(1+zoom*7,1+zoom*7);c.translate(-180,-400);
  [-1,0,1].forEach((d,i)=>{
    const w=220+open*70,h=80+show*40,x=180-w/2,y=400+d*(85+open*55)-h/2;
    c.globalAlpha=d?1-zoom:1;
    box(c,x,y,w,h,14+(1-show)*26,v("--card"));c.strokeStyle="#60A5FA";c.lineWidth=2/(1+zoom*7);c.stroke();
    box(c,x+12,y+12,w-24,16,5,"#2563EB");
    for(let r=0;r<3;r++)for(let col=0;col<3;col++){
      const p=clamp(show*2-(r*.25+col*.15+i*.05));
      box(c,x+14+col*(w-28)/3,y+40+r*(h-44)/3,((w-28)/3-12)*p,6,3,v("--border"));
    }
  });
  c.restore();
  c.save();c.globalAlpha=clamp((e-1700)/250);c.fillStyle=v("--bg");c.fillRect(-ox/scale,-oy/scale,innerWidth/scale,innerHeight/scale);c.restore();
}
function frame(now){
  const t=still?0:now,e=now-since;
  const k=still?1:clamp((now-born)/1400),drop=-(1-(1+2.4*Math.pow(k-1,3)+1.4*Math.pow(k-1,2)))*560;
  for(const c of[bg,fg]){c.setTransform(1,0,0,1,0,0);c.clearRect(0,0,back.width,back.height);c.setTransform(scale*devicePixelRatio,0,0,scale*devicePixelRatio,ox*devicePixelRatio,oy*devicePixelRatio)}
  if(mode==="idle"||mode==="shatter")platform(bg,t);
  if(mode==="idle")bg.translate(0,drop);
  if(mode==="broken")rebuild(fg,t);
  else{
    const shake=Math.max(0,1-(now-hit)/600)*Math.sin((now-hit)/28)*11;
    swayX=still?0:shake;swayY=0; // the form stays still unless the password is wrong
    const happy=mode==="open",lift=happy?ease(clamp(e/500))*300:0;
    const angry=!happy&&wrong&&now-hit<2000;
    const ax=180+swayX*.4+(angry&&!still?Math.sin(now/35)*3:0),ay=130+Math.sin(t/480)*5-lift;
    if(!happy){
      for(const[x,sx,sag]of[[72,-20,-9],[180,0,3],[288,20,9]])rope(bg,ax+sx,ay+24,x+swayX,(x===180?226:240)+swayY,sag+Math.sin(t/300+x)*2);
      bg.save();bg.translate(swayX,swayY);database(bg,wrong?"#ff7b7b":"#60A5FA",happy?Math.floor(e/220):0);bg.restore();
    }else if(still)database(bg,"#60A5FA",3);
    if(happy)$("msg").textContent=e<1500?"Login successful":"";
    agent(bg,ax,ay,1.28,t,"#38BDF8",happy?"happy":angry?"angry":"",!happy&&(document.activeElement===$("u")||document.activeElement===$("p")));
    form.style.transform=`translate(${swayX}px,${swayY+(mode==="idle"?drop:0)}px)`;
        if(wrong&&!happy)drawCracks(fg,clamp((now-hit)/450));
    if(happy&&!still)explore(fg,e);
    if(mode==="shatter"&&e>1000)setMode("broken");
  }
  drawBits(fg);
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

function miss(count){
  wrong=count;hit=performance.now();
  if(!still)for(let i=0;i<14;i++)chip(...[cracks[count-1][i%5][0],cracks[count-1][i%5][1]],Math.random()*5-2.5,-Math.random()*4,7,6,i%2?"#475569":"#ff8080");
}
function lock(seconds){
  lockEnd=Date.now()+seconds*1000;try{sessionStorage.setItem("datamind-lock",lockEnd)}catch{}
  button.disabled=true;document.activeElement.blur();
}
function shatter(){
  setMode("shatter");
  setTimeout(()=>{
    stage.classList.add("off");
    if(!still)for(let row=0;row<7;row++)for(let col=0;col<7;col++)chip(66+col*38,250+row*40,(col-3)*1.6+Math.random()*2,-Math.random()*7,34,34,(row+col)%2?"#475569":"#1E3A8A");
    wrong=0;setMode("broken");
  },900);
}

// A different account must not inherit the previous account's open chat.
function forgetOtherUser(name){
  try{
    if(localStorage.getItem("datamind-user")!==name){
      localStorage.removeItem("datamind-current-thread");
      indexedDB.deleteDatabase("datamind-chat-cache");
      localStorage.setItem("datamind-user",name);
    }
  }catch{}
}

form.onsubmit=async e=>{
  e.preventDefault();
  if(button.disabled)return;
  $("msg").textContent="";button.disabled=true;
  const name=$("u").value;
  try{
    const r=await fetch("/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({username:name,password:$("p").value})});
    if(r.ok){
      forgetOtherUser(name);document.activeElement.blur();wrong=0;setMode("open");$("msg").style.color="#64748B";
      form.style.opacity=0;setTimeout(()=>location.href="/",2000);return;
    }
    const data=await r.json();
    $("msg").textContent=data.detail;
    if(r.status===429){
      const seconds=data.retry_after||30;lock(seconds);miss(3);
      $("msg").textContent="3 wrong tries. Sign-in opens after the rebuild.";
      setTimeout(shatter,100);return;
    }
    if(r.status===401){
      const left=data.attempts_left;miss(3-left);
      $("msg").textContent=`Wrong username or password. ${left} ${left===1?"try":"tries"} left.`;
    }
  }catch{$("msg").textContent="Cannot reach the server."}
  button.disabled=false;
};

try{
  const end=Number(sessionStorage.getItem("datamind-lock"));
  if(end>Date.now()){lockEnd=Math.min(end,Date.now()+30000);button.disabled=true;setMode("broken")}
}catch{}
