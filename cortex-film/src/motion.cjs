const {gsap}=require('../work/node_modules/gsap')
const fs=require('fs')
const fps=+(process.argv[2]||30)
const sequence=gsap.timeline({paused:true,defaults:{ease:'power3.out'}})
const controls=Object.fromEntries(Array.from({length:20},(_,i)=>['k'+i,0]))
const beat=(k,start,duration,to=1,ease='power3.out')=>{
 sequence.to(controls,{['k'+k]:to,duration,ease},start)
}
sequence.addLabel("Cut",4).addLabel("Reveal",8).addLabel("Task",12).addLabel("Team",16).addLabel("Tools",22.5).addLabel("Pause",34).addLabel("Replay",36).addLabel("Resolve",44)
beat(0,.15,.78);beat(0,1.71,.29,0,'power2.in')
beat(1,2.025,1.74,87,'power1.inOut')
beat(2,5.91,.54);beat(2,7.53,.39,0,'power2.in')
beat(3,8.84,.77);beat(3,11.37,.32,0,'power2.in')
beat(4,12,1.2);beat(4,13.04,1.11,2,'power3.inOut');beat(4,15.46,.54,3,'power3.in')
beat(5,16.06,.89);beat(5,19.5,.5,0,'power2.in')
beat(6,20,.77);beat(6,22.12,.38,0,'power3.in')
beat(7,22.5,.84);beat(7,23.75,.97,2,'expo.inOut')
beat(8,26.12,1.66,91.13,'power2.inOut')
beat(9,30.05,.72);beat(10,30.77,.94,1,'power2.inOut')
beat(11,31.72,.13,.86,'power1.in');beat(11,31.85,.3,0,'back.out(1.7)')
beat(12,36,.75);beat(12,39.46,.54,0,'power2.in')
beat(13,40,.75);beat(13,41.02,1.25,2,'power2.inOut');beat(13,43.68,.32,3,'power2.in')
beat(14,44.04,.91)
const frames=new Float32Array(fps*49*20)
for(let i=0;i<49*fps;i++){
 sequence.seek(i/fps)
 for(let j=0;j<20;j++)frames[i*20+j]=controls['k'+j]
}
fs.writeFileSync('work/keys.bin',Buffer.from(frames.buffer))
