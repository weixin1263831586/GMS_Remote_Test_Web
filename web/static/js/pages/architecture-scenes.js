/**
 * Render the architecture compositions from architecture-scene-data.js.
 * Canonical protocol diagrams remain under docs/architecture, not as duplicate
 * expandable UI content. This renderer uses static local scene descriptions.
 */
(function () {
  'use strict';
  const data = window.ArchitectureSceneData;
  if (!data) return;
  const iconRoot = '/static/icons/ui.svg#';
  const legendNames = {access:'用户 / Agent',control:'Controller / 调度',worker:'Worker / 执行',resource:'设备 / 资源',channel:'设备 / 数据通道',teal:'ADB / 调试代理',external:'外部系统'};
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (char) {
      return { '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[char];
    });
  }
  function icon(name) {
    return '<svg class="arch-scene-icon" aria-hidden="true" focusable="false"><use href="'
      + iconRoot + esc(name) + '"></use></svg>';
  }
  function makeLanes(graph) {
    if (!Array.isArray(graph.lanes) || !graph.lanes.length) return '';
    const laneHeight = (graph.h || 520) - 16;
    return graph.lanes.map(function (lane) {
      return '<div class="arch-scene-lane" style="left:' + lane[0]
        + 'px;top:8px;width:' + lane[1] + 'px;height:' + laneHeight + 'px">'
        + '<div class="arch-scene-lane-header">' + esc(lane[2]) + '</div></div>';
    }).join('');
  }
  function makeNode(node) {
    const id=node[0],title=node[1],sub=node[2],symbol=node[3],tone=node[4],
      x=node[5],y=node[6],w=node[7],h=node[8],items=node[9];
    const chips=items.map(function(item) {
      // Display the concise single-line label, but retain the complete term
      // as the hover tooltip / accessible description when a label is shortened.
      const display=Array.isArray(item)?item[0]:item;
      const full=Array.isArray(item)?item[1]:item;
      return '<span class="arch-scene-chip" title="'+esc(full)+'" aria-label="'+esc(full)+'">'
        +'<span>'+esc(display)+'</span></span>';
    }).join('');
    return '<article class="arch-scene-node arch-scene-node--'+esc(tone)+'" data-scene-node="'+esc(id)
      +'" style="left:'+x+'px;top:'+y+'px;width:'+w+'px;height:'+h+'px">'
      +'<header><span class="arch-scene-node-icon">'+icon(symbol)+'</span><span class="arch-scene-title"><strong>'
      +esc(title)+'</strong><small>'+esc(sub)+'</small></span></header>'
      +'<div class="arch-scene-chips">'+chips+'</div></article>';
  }
  // Every scene is authored as orthogonal M/H/V routes.  Convert their sharp
  // elbow joins to short quadratic arcs, and keep arrowheads off node borders.
  // This changes presentation only: edge direction/ownership stays in scene data.
  function orthogonalPoints(value) {
    const tokens=String(value).match(/[MHVL]|-?\d+(?:\.\d+)?/g)||[];
    const points=[];let x=0,y=0;
    for(let i=0;i<tokens.length;) {
      const command=tokens[i++];
      if(command==='M'||command==='L') {
        x=Number(tokens[i++]);y=Number(tokens[i++]);
      }else if(command==='H')x=Number(tokens[i++]);
      else if(command==='V')y=Number(tokens[i++]);
      else return [];
      if(!Number.isFinite(x)||!Number.isFinite(y))return [];
      if(!points.length||points[points.length-1][0]!==x||points[points.length-1][1]!==y)
        points.push([x,y]);
    }
    return points;
  }
  function roundedRoute(value) {
    const pts=orthogonalPoints(value);
    if(pts.length<2)return value;
    pts[0]=pts[0].slice();pts[pts.length-1]=pts[pts.length-1].slice();
    // The drawn line stops 5px before the actual node edge; SVG marker tips
    // never sit on top of border strokes or clip into adjacent components.
    for(const [which,next,sign] of [[0,1,1],[pts.length-1,pts.length-2,1]]) {
      const dx=pts[next][0]-pts[which][0],dy=pts[next][1]-pts[which][1];
      const len=Math.hypot(dx,dy),inset=Math.min(5,len/4);
      if(len) {
        pts[which][0]+=dx/len*inset*sign;
        pts[which][1]+=dy/len*inset*sign;
      }
    }
    const fmt=n=>Number(n.toFixed(2));
    let d='M'+fmt(pts[0][0])+' '+fmt(pts[0][1]);
    for(let i=1;i<pts.length-1;i++){
      const a=pts[i-1],b=pts[i],c=pts[i+1];
      const ab=Math.hypot(b[0]-a[0],b[1]-a[1]);
      const bc=Math.hypot(c[0]-b[0],c[1]-b[1]);
      if(!ab||!bc)continue;
      const turn=(b[0]-a[0])*(c[1]-b[1])-(b[1]-a[1])*(c[0]-b[0]);
      if(!turn){d+=' L'+fmt(b[0])+' '+fmt(b[1]);continue;}
      const radius=Math.min(20,ab/3,bc/3);
      const x1=b[0]-(b[0]-a[0])/ab*radius,y1=b[1]-(b[1]-a[1])/ab*radius;
      const x2=b[0]+(c[0]-b[0])/bc*radius,y2=b[1]+(c[1]-b[1])/bc*radius;
      d+=' L'+fmt(x1)+' '+fmt(y1)+' Q'+fmt(b[0])+' '+fmt(b[1])+' '+fmt(x2)+' '+fmt(y2);
    }
    d+=' L'+fmt(pts[pts.length-1][0])+' '+fmt(pts[pts.length-1][1]);
    return d;
  }
  function makeEdges(id,graph) {
    const widthLimit=graph.w||1200;
    const defs=['data','command','report','both'].map(function(type){
      return '<marker id="arch-scene-'+id+'-'+type+'" markerUnits="userSpaceOnUse" markerWidth="8" markerHeight="8" refX="7.2" refY="4" orient="auto-start-reverse">'
        +'<path class="arch-scene-marker--'+type+'" d="M0 0 L8 4 L0 8 Z"/></marker>';
    }).join('');
    const paths=graph.edges.map(function(edge){
      const type=edge[1];
      const arrows=type==='both'?' marker-start="url(#arch-scene-'+id+'-both)"':'';
      const route=esc(roundedRoute(edge[0]));
      return '<path class="arch-scene-path arch-scene-path--'+type+'" d="'+route
        +'"'+arrows+' marker-end="url(#arch-scene-'+id+'-'+type+')">'
        +(edge[2]?'<title>'+esc(edge[2])+'</title>':'')+'</path>';
    }).join('');
    const labels=graph.edges.map(function(edge,index){
      if(!edge[2] || edge.length<5)return '';
      return '<g data-scene-edge-label="'+index+'">'
        +'<rect class="arch-scene-edge-pill arch-scene-edge-pill--'+edge[1]+'"/>'
        +'<text class="arch-scene-edge-label">'+esc(edge[2])+'</text></g>';
    }).join('');
    return '<svg class="arch-scene-wires" xmlns="http://www.w3.org/2000/svg" width="'+widthLimit+'" height="'+graph.h
      +'" viewBox="0 0 '+widthLimit+' '+graph.h+'" aria-hidden="true" focusable="false"><defs>'
      +defs+'</defs>'+paths+labels+'</svg>';
  }
  function makeScene(id,graph) {
    const lanes=makeLanes(graph);
    const nodes=graph.nodes.map(makeNode).join('');
    const legend=graph.legend.map(function(pair){
      return '<li><i class="arch-scene-swatch arch-scene-swatch--'+esc(pair[0])+'"></i>'
        +esc(pair[1]||legendNames[pair[0]])+'</li>';
    }).join('');
    const boundary=graph.boundary.map(function(item){return '<li>'+esc(item)+'</li>';}).join('');
    return '<div class="arch-scene-layout" data-scene-view="'+id+'">'
      +'<div class="arch-scene-scroll" role="region" aria-label="'+esc(id)+' 拓扑，可横向滚动查看全部节点" tabindex="0">'
      +'<div class="arch-scene-canvas arch-scene-canvas--'+id+'" style="width:'+(graph.w||1200)+'px;height:'+graph.h+'px">'
      +makeEdges(id,graph)+lanes+nodes+'</div></div>'
      +'<aside class="arch-scene-sidebar" aria-label="图例及关键边界">'
      +'<section class="arch-scene-sidecard"><h3>'+icon('layout')+' 图例说明</h3><ul class="arch-scene-legend">'
      +legend+'</ul><div class="arch-scene-edge-key"><i class="arch-scene-line arch-scene-line--data"></i>设备 / 业务数据</div>'
      +'<div class="arch-scene-edge-key"><i class="arch-scene-line arch-scene-line--report"></i>事件 / ACK / 结果</div>'
      +'<div class="arch-scene-edge-key"><i class="arch-scene-line arch-scene-line--command"></i>受控命令 / 授权</div></section>'
      +'<section class="arch-scene-sidecard"><h3>'+icon('shield')+' 关键边界</h3><ul class="arch-scene-boundaries">'
      +boundary+'</ul></section></aside></div>';
  }
  function makeCards(graph) {
    return graph.cards.map(function(card) {
      const type=card[1];
      const rows=card[2].map(function(cols) {
        return '<tr><th scope="row">'+esc(cols[0])+'</th><td>'+cols.slice(1).map(esc).join(' · ')+'</td></tr>';
      }).join('');
      const symbol=type==='risk'?'warning':type==='worker'?'server':'workflow';
      return '<article class="arch-v2-info-panel arch-v2-mini arch-scene-bottom-card arch-scene-bottom-card--'+type+'">'
        +'<h2>'+icon(symbol)+esc(card[0])+'</h2><div class="arch-scene-tablewrap">'
        +'<table class="ui-detail-table"><tbody>'+rows+'</tbody></table></div></article>';
    }).join('');
  }
  function mount() {
    Object.keys(data).forEach(function(id){
      const pane=document.querySelector('[data-arch-pane="'+id+'"]');
      if(!pane || pane.dataset.archSceneReady==='true')return;
      const panel=pane.querySelector('.arch-v2-panel');
      const old=panel && panel.querySelector('.arch-v2-svg-frame');
      if(!old)return;
      const root=document.createElement('div');
      root.innerHTML=makeScene(id,data[id]);
      const sceneEl=root.firstElementChild;
      old.replaceWith(sceneEl);
      const bottom=pane.querySelector('.arch-v2-flow-bottom');
      if(bottom) bottom.innerHTML=makeCards(data[id]);
      panel.classList.add('arch-scene-panel');
      pane.dataset.archSceneReady='true';
    });
  }
  // Anchor pills to their own route rather than searching an arbitrary area
  // around a hard-coded label coordinate. Use the real SVG text metrics so
  // Chinese and English receive the same padding at the final visual scale.
  function positionEdgeLabels(canvas,graph,scale,textScale,bounds) {
    const occupied=[];
    const gap=5/scale;
    const nodes=graph.nodes.map(n=>({left:n[5],right:n[5]+n[7],top:n[6],bottom:n[6]+n[8]}));
    if(Array.isArray(graph.lanes)){
      graph.lanes.forEach(l=>nodes.push({left:l[0],right:l[0]+l[1],top:8,bottom:38}));
    }
    const intersects=(a,b,p)=>a.left<b.right+p&&a.right>b.left-p&&a.top<b.bottom+p&&a.bottom>b.top-p;
    const routes=graph.edges.map(edge=>orthogonalPoints(edge[0]));
    const segments=routes.map(points=>points.slice(1).map((b,i)=>[points[i],b]));
    const lines=Array.from(canvas.querySelectorAll('.arch-scene-path'),path=>{
      const length=path.getTotalLength();
      const count=Math.max(1,Math.ceil(length/4));
      let a=path.getPointAtLength(0);
      return Array.from({length:count},(_,index)=>{
        const b=path.getPointAtLength(length*(index+1)/count);
        const box={left:Math.min(a.x,b.x),right:Math.max(a.x,b.x),
          top:Math.min(a.y,b.y),bottom:Math.max(a.y,b.y)};
        a=b;
        return box;
      });
    });
    const distance=(x,y,a,b)=>{
      const dx=b[0]-a[0],dy=b[1]-a[1];
      const t=Math.max(0,Math.min(1,((x-a[0])*dx+(y-a[1])*dy)/(dx*dx+dy*dy||1)));
      return Math.hypot(x-a[0]-t*dx,y-a[1]-t*dy);
    };
    canvas.querySelectorAll('[data-scene-edge-label]').forEach(group=>{
      const index=Number(group.dataset.sceneEdgeLabel),edge=graph.edges[index];
      const hint=edge[5]||{};
      const label=group.querySelector('text'),pill=group.querySelector('rect');
      label.setAttribute('x',0);label.setAttribute('y',0);
      const metrics=label.getBBox();
      const width=Math.ceil(Math.max(metrics.width,label.getComputedTextLength())+14*textScale/scale);
      const height=Math.ceil(Math.max(metrics.height+6*textScale/scale,20*textScale/scale));
      const candidates=[];
      function add(cx,cy,penalty=0) {
        const box={cx,cy,left:cx-width/2,right:cx+width/2,top:cy-height/2,bottom:cy+height/2};
        if(box.left<bounds.left||box.right>bounds.left+bounds.width||
           box.top<bounds.top||box.bottom>bounds.top+bounds.height)return;
        if(nodes.some(n=>intersects(box,n,2))||occupied.some(n=>intersects(box,n,3)))return;
        const own=lines[index].some(line=>intersects(box,line,4/scale));
        const foreign=lines.some((parts,i)=>i!==index&&parts.some(line=>intersects(box,line,2/scale)));
        const near=Math.min(...segments[index].map(([a,b])=>distance(cx,cy,a,b)));
        const score=near+Math.hypot(cx-edge[3],cy-edge[4])*.35+penalty;
        // Compare collision classes before scores: never choose a pill on
        // the wire merely because its center is closer to the authored anchor.
        candidates.push({...box,collision:(foreign?2:0)+(own?1:0),score});
      }
      segments[index].forEach(([a,b],segment)=>{
        const horizontal=a[1]===b[1];
        const lo=Math.min(a[horizontal?0:1],b[horizontal?0:1]);
        const hi=Math.max(a[horizontal?0:1],b[horizontal?0:1]);
        const mid=(lo+hi)/2;
        const preferred=hint.segment===segment;
        const segmentPenalty=hint.segment!=null&&!preferred?160:0;
        const projection=Math.max(lo,Math.min(hi,edge[horizontal?3:4]));
        // A label must prefer the middle of the straight span, away from
        // rounded elbows and arrowheads. Short spans still get a midpoint.
        const half=horizontal?width/2:height/2;
        const safe=Math.min((hi-lo)/2,half+Math.min(20,(hi-lo)/3));
        const clamp=v=>Math.max(lo+safe,Math.min(hi-safe,v));
        const along=[mid,clamp(projection),clamp(lo+(hi-lo)*.2),clamp(lo+(hi-lo)*.35),clamp(lo+(hi-lo)*.65),clamp(lo+(hi-lo)*.8)];
        along.forEach(v=>{
          const centerPenalty=Math.abs(v-mid)*(preferred?3:.7);
          const place=(side,cx,cy)=>add(cx,cy,segmentPenalty+centerPenalty+
            (hint.side&&hint.side!==side?60:0));
          if(horizontal){
            place('above',v,a[1]-height/2-gap);
            place('below',v,a[1]+height/2+gap);
          }else{
            place('left',a[0]-width/2-gap,v);
            place('right',a[0]+width/2+gap,v);
          }
          // Only a compact gap with no clear adjacent placement may use
          // an inline pill. The collision class makes this a last resort.
          if(v>lo+8&&v<hi-8)add(horizontal?v:a[0],horizontal?a[1]:v,segmentPenalty+80);
        });
      });
      // Search near the authored anchor only if straight-span placements
      // cannot avoid the wires. Keep all valid candidates for comparison.
      if(!candidates.some(c=>c.collision===0)){
        for(let radius=0;radius<=80;radius+=4){
          for(let dx=-radius;dx<=radius;dx+=4){
            const dy=radius-Math.abs(dx);
            add(edge[3]+dx,edge[4]+dy,120);
            if(dy)add(edge[3]+dx,edge[4]-dy,120);
          }
          if(candidates.some(c=>c.collision===0))break;
        }
      }
      candidates.sort((a,b)=>a.collision-b.collision||a.score-b.score);
      const position=candidates[0]||{cx:edge[3],cy:edge[4],left:edge[3]-width/2,top:edge[4]-height/2,
        right:edge[3]+width/2,bottom:edge[4]+height/2};
      occupied.push(position);
      pill.setAttribute('x',position.left);pill.setAttribute('y',position.top);
      pill.setAttribute('width',width);pill.setAttribute('height',height);
      pill.setAttribute('rx',height/2);
      label.setAttribute('x',position.cx);
      label.setAttribute('y',position.cy-metrics.y-metrics.height/2);
    });
  }
  // Fit actual content rather than the authoring canvas, retaining one scale
  // for text, nodes and routes. The authored coordinates remain unchanged.
  function contentBounds(canvas,includeLabels=true) {
    const nodes=[...canvas.querySelectorAll('.arch-scene-node,.arch-scene-lane')];
    const boxes=nodes.map(node=>({
      x:node.offsetLeft,y:node.offsetTop,width:node.offsetWidth,height:node.offsetHeight
    }));
    canvas.querySelectorAll(includeLabels
      ?'.arch-scene-path,.arch-scene-edge-pill,.arch-scene-edge-label':'.arch-scene-path')
      .forEach(shape=>boxes.push(shape.getBBox()));
    const left=Math.min(...boxes.map(box=>box.x));
    const top=Math.min(...boxes.map(box=>box.y));
    return {nodes,left,top,
      width:Math.max(...boxes.map(box=>box.x+box.width))-left,
      height:Math.max(...boxes.map(box=>box.y+box.height))-top};
  }
  function fitScenes() {
    const pane=document.querySelector('[data-arch-pane]:not([hidden])');
    if(!pane || pane.dataset.archSceneReady!=='true')return;
    const canvas=pane.querySelector('.arch-scene-canvas');
    const scroll=pane.querySelector('.arch-scene-scroll');
    const layout=pane.querySelector('.arch-scene-layout');
    const panel=pane.querySelector('.arch-scene-panel');
    const bottom=pane.querySelector('.arch-v2-bottom');
    const wires=canvas.querySelector('.arch-scene-wires');
    canvas.style.zoom='1';
    const geometry=contentBounds(canvas,false);
    const pad=parseFloat(getComputedStyle(scroll).getPropertyValue('--scene-content-inset'));
    const widthScale=(scroll.clientWidth-2*pad)/geometry.width;
    const mainStyle=getComputedStyle(pane.parentElement);
    const bottomStyle=getComputedStyle(bottom);
    const layoutStyle=getComputedStyle(layout);
    const panelStyle=getComputedStyle(panel);
    const heightRoom=window.innerHeight-pane.getBoundingClientRect().top
      -parseFloat(mainStyle.paddingBottom)-bottom.getBoundingClientRect().height
      -parseFloat(bottomStyle.marginTop)-parseFloat(layoutStyle.paddingTop)
      -parseFloat(layoutStyle.paddingBottom)-parseFloat(panelStyle.borderTopWidth)
      -parseFloat(panelStyle.borderBottomWidth)-2-2*pad;
    // Stacked legends on narrow screens keep natural vertical scrolling.
    // A readable minimum scale preserves access via the diagram's own scrollbar.
    const sideBySide=getComputedStyle(layout).gridTemplateColumns.split(' ').length>1;
    const scale=Math.max(0.58,Math.min(widthScale,sideBySide?heightRoom/geometry.height:Infinity));
    // Same visible typography for all eight scenes at the same viewport.
    // Only the graph geometry is fitted independently; compact viewports
    // share one responsive text factor instead of per-scene font sizes.
    let textScale = 1;
    if (innerWidth <= 760) {
      textScale = 0.75;
    } else if (innerWidth <= 1190 || innerHeight < 780) {
      textScale = 0.85;
    }
    canvas.style.setProperty('--scene-text-ratio',String(textScale/scale));
    positionEdgeLabels(canvas,data[pane.dataset.archPane],scale,textScale,geometry);
    const bounds=contentBounds(canvas);
    const inset=pad/scale;
    const x=bounds.left-inset,y=bounds.top-inset;
    const width=bounds.width+2*inset,height=bounds.height+2*inset;
    canvas.style.width=width+'px';
    canvas.style.height=height+'px';
    canvas.style.setProperty('--scene-shift-x',-x+'px');
    canvas.style.setProperty('--scene-shift-y',-y+'px');
    wires.setAttribute('width',width);
    wires.setAttribute('height',height);
    wires.setAttribute('viewBox',[x,y,width,height].join(' '));
    canvas.style.zoom=String(scale);
    const rowHeight=sideBySide&&heightRoom>0?Math.max(Math.ceil(height*scale)+2,Math.floor(heightRoom+2*pad)):0;
    if(rowHeight>0)layout.style.setProperty('--scene-row-height',rowHeight+'px');
    else layout.style.removeProperty('--scene-row-height');
  }
  function mounted() {
    mount();
    requestAnimationFrame(fitScenes);
    document.fonts.ready.then(()=>requestAnimationFrame(fitScenes));
    // Tab selection is controlled exclusively by the shared workspace-tabs
    // implementation, not by this viewport-fitting layer.
    document.querySelectorAll('[data-arch-pane]').forEach(function(pane){
      window.GmsResources.document.mutationObserver(function(){
        if(!pane.hidden)requestAnimationFrame(fitScenes);
      }, pane, {attributes:true,attributeFilter:['hidden']});
    });
    window.GmsResources.listen(window, 'resize', fitScenes);
  }
  if(document.readyState==='loading')window.GmsResources.listen(document, 'DOMContentLoaded', mounted, {once:true});
  else mounted();
})();
