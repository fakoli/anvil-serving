// Production assets with a loopback-only, synthetic memory API.
import {test,expect} from '@playwright/test';
import {createServer} from 'node:http';
import {readFile} from 'node:fs/promises';
const path='/_anvil-connect/home',digest='d'.repeat(64);
let server,base,state;
test.beforeAll(async()=>{
  const root=new URL('../internal/httpedge/portal/',import.meta.url),assets={};
  for(const name of ['home.html','home.js','home.css']) assets[name]=await readFile(new URL(name,root),'utf8');
  server=createServer(async(req,res)=>{
    res.setHeader('Cache-Control','no-store');
    if(req.url===path){res.setHeader('Content-Type','text/html');res.end(assets['home.html'].replaceAll('{{.}}',path));return;}
    const name=req.url.slice(path.length+1);
    if(name==='logo.png'){res.setHeader('Content-Type','image/png');res.end(await readFile(new URL(name,root)));return;}
    if(['home.js','home.css'].includes(name)){res.setHeader('Content-Type',name.endsWith('js')?'text/javascript':'text/css');res.end(assets[name]);return;}
    if(req.url===path+'/data'){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({services:[],router_keys:true,account_url:'#',passkeys_url:'#',logout_path:'/logout'}));return;}
    if(req.url==='/logout'){res.writeHead(204);res.end();return;}
    if(req.url===path+'/router-keys'){res.setHeader('Content-Type','application/json');res.setHeader('X-CSRF-Token','fixture-key-csrf');res.end(JSON.stringify({account:null,keys:[],usage:[],usage_totals:{requests:0,errors:0,rate_limited:0},usage_window:'',accounts:null,models:[],paths:[]}));return;}
    if(req.url===path+'/memory'){
      if(state.lost){res.writeHead(401);res.end();return;}
      res.setHeader('Content-Type','application/json');res.setHeader('X-CSRF-Token','fixture-csrf');
      if(req.method==='GET'){res.end(JSON.stringify({proposals:state.pending?[{id:'proposal-1',digest,action:'correction'}]:[]}));return;}
      if(req.headers['x-csrf-token']!=='fixture-csrf'){res.writeHead(403);res.end();return;}
      const chunks=[];for await(const chunk of req)chunks.push(chunk);const op=JSON.parse(Buffer.concat(chunks));state.operations.push(op);
      if(op.operation==='history'){res.end(JSON.stringify({decisions:state.history}));return;}
      if(op.operation==='review'){res.end(JSON.stringify({proposal:{id:'proposal-1',digest,action:'correction',source_id:'source-1',source_revision:'r1',source_digest:digest,audience:['personal'],proposed_text:'Updated personal fact',evidence:state.evidence}}));return;}
      if(op.operation==='decide'){
        if(state.stale){res.writeHead(409);res.end();return;}
        state.pending=false;state.history.push({id:'proposal-1',action:'correction',status:op.decision==='approve'?'approved':'rejected',source_revision:'r1'});
        res.end(JSON.stringify({proposal:{id:'proposal-1',status:state.history[0].status}}));return;
      }
    }
    res.writeHead(404);res.end();
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));base=`http://127.0.0.1:${server.address().port}${path}`;
});
test.afterAll(async()=>{await new Promise(resolve=>server.close(resolve));});
test.beforeEach(()=>{state={pending:true,history:[],operations:[],stale:false,lost:false,evidence:{before:'Earlier personal fact',uncertainty:'Date is approximate',complete:false}};});
for(const viewport of [{name:'desktop',width:1280,height:900},{name:'mobile',width:390,height:844}]) {
  test(`review, redact and approve on ${viewport.name}`,async({page})=>{
    await page.setViewportSize({width:viewport.width,height:viewport.height});const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
    await expect(page.getByText('Evidence is incomplete. Review with care.')).toBeVisible();await expect(page.getByText('Uncertainty: Date is approximate')).toBeVisible();
    await expect(page.getByText('Earlier personal fact')).toBeVisible();await expect(page.getByText('Updated personal fact',{exact:true})).toBeVisible();await expect(page.getByText('Audience: personal')).toBeVisible();
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    await page.screenshot({path:test.info().outputPath(`memory-${viewport.name}.png`),fullPage:true});
    await page.getByLabel('Text to approve').fill('Redacted personal fact');await page.getByRole('button',{name:'Approve proposal'}).click();
    await expect(page.locator('#memory-history')).toContainText('approved');await expect(page.locator('#memory-review')).toBeEmpty();
    expect(state.operations.find(op=>op.operation==='decide')).toEqual({operation:'decide',proposal_id:'proposal-1',decision:'approve',expected_digest:digest,reviewed_text:'Redacted personal fact'});
    await expect(page.locator('#memory-history')).not.toContainText('personal fact');expect(errors).toEqual([]);
  });
}
test('rejection and stale decisions require a fresh review',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();state.stale=true;
  await page.getByRole('button',{name:'Reject proposal'}).click();await expect(page.locator('#memory-notice')).toContainText('Refresh and review');
  await expect(page.locator('#memory-review')).toBeEmpty();state.stale=false;await page.getByRole('button',{name:'Review proposal-1'}).click();
  await page.getByRole('button',{name:'Reject proposal'}).click();await expect(page.locator('#memory-history')).toContainText('rejected');
  expect(state.operations.filter(op=>op.operation==='decide').map(op=>op.decision)).toEqual(['reject','reject']);
});
test('loss of session removes personal review content',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();await expect(page.getByText('Earlier personal fact')).toBeVisible();
  state.lost=true;await page.locator('#memory-refresh').click();await expect(page.locator('#memory')).toBeHidden();
  await expect(page.locator('#memory-review')).toBeEmpty();await expect(page.locator('#memory-list')).toBeEmpty();await expect(page.locator('#memory-history')).toBeEmpty();
  expect(await page.locator('body').innerText()).not.toContain('personal fact');
});
test('missing evidence is presented as unavailable',async({page})=>{
  state.evidence={before:'',uncertainty:'',complete:false};await page.goto(base);
  await page.getByRole('button',{name:'Review proposal-1'}).click();
  await expect(page.getByText('Not available',{exact:true})).toBeVisible();
  await expect(page.getByText('Evidence is incomplete. Review with care.')).toBeVisible();
});
