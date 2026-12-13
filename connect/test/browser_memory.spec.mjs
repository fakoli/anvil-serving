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
    if(req.url==='/logout'){state.lost=true;res.writeHead(state.logoutStatus||204);res.end();return;}
    if(req.url===path+'/router-keys'){state.keyCalls++;if(state.holdKeys) await new Promise(resolve=>{state.releaseKeys=resolve;});res.setHeader('Content-Type','application/json');res.setHeader('X-CSRF-Token','fixture-key-csrf');res.end(JSON.stringify({account:null,keys:[],usage:[],usage_totals:{requests:0,errors:0,rate_limited:0},usage_window:'',accounts:null,models:[],paths:[]}));return;}
    if(req.url===path+'/memory'){
      state.memoryCalls++;
      if(state.lost){res.writeHead(401);res.end();return;}
      if(state.failRefresh && !state.pending){res.writeHead(state.failRefresh===401?401:503);res.end();return;}
      res.setHeader('Content-Type','application/json');res.setHeader('X-CSRF-Token','fixture-csrf');
      if(req.method==='GET'){
        if(state.holdList) {await new Promise(resolve=>{state.releaseList=resolve;});if(state.heldListUnauthorized){res.writeHead(401);res.end();return;}}
        if(state.listStatus){res.writeHead(state.listStatus);res.end();return;}
        res.end(JSON.stringify(state.listPayload||{proposals:state.pending?[{id:'proposal-1',digest,action:state.action||'correction'}]:[]}));return;
      }
      if(req.headers['x-csrf-token']!=='fixture-csrf'){res.writeHead(403);res.end();return;}
      const chunks=[];for await(const chunk of req)chunks.push(chunk);const op=JSON.parse(Buffer.concat(chunks));state.operations.push(op);
      if(op.operation==='history'){res.end(JSON.stringify({decisions:state.history}));return;}
      if(op.operation==='reconcile_publication'){
        if(state.holdPublication) await new Promise(resolve=>{state.releasePublication=resolve;});
        const item=state.history.find(item=>item.id===op.proposal_id&&item.publication_status==='unknown');
        if(!item){res.writeHead(409);res.end();return;}
        item.publication_status='applied';
        res.end(JSON.stringify({publication:{id:item.id,status:'applied'}}));return;
      }
      if(op.operation==='review'){if(state.holdReview) await new Promise(resolve=>{state.releaseReview=resolve;});res.end(JSON.stringify({proposal:{id:'proposal-1',digest,action:'correction',source_id:'source-1',source_revision:'r1',source_digest:digest,audience:['personal'],proposed_text:'Updated personal fact',evidence:{...state.evidence,raw:'HIDDEN_RAW_EVIDENCE_SENTINEL'}}}));return;}
      if(op.operation==='decide'){
        if(state.stale){res.writeHead(409);res.end();return;}
        state.pending=false;state.history.push({id:'proposal-1',action:'correction',status:op.decision==='approve'?'approved':'rejected',source_revision:'r1'});
        res.end(JSON.stringify({proposal:{id:state.resultID||'proposal-1',status:state.resultStatus||state.history[0].status}}));return;
      }
    }
    res.writeHead(404);res.end();
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));base=`http://127.0.0.1:${server.address().port}${path}`;
});
test.afterAll(async()=>{await new Promise(resolve=>server.close(resolve));});
test.beforeEach(()=>{state={pending:true,history:[],operations:[],stale:false,lost:false,failRefresh:false,keyCalls:0,memoryCalls:0,evidence:{before:'Earlier personal fact',uncertainty:'Date is approximate',complete:false}};});

for(const [reason,status] of [['the route is missing',404],['the upstream is unavailable',503],['the account is unenrolled',403]]) {
  test(`optional review stays hidden when ${reason}`,async({page})=>{
    state.listStatus=status;
    const probe=page.waitForResponse(response=>response.url().endsWith('/memory')&&response.status()===status);
    await page.goto(base);await probe;
    await expect(page.locator('#memory-refresh')).toBeEnabled();
    await expect(page.locator('#memory')).toBeHidden();
    await expect(page.locator('#memory-notice')).toBeEmpty();
    await expect(page.getByRole('heading',{name:'Router API keys'})).toBeVisible();
    await page.evaluate(()=>{
      Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.waitForTimeout(150);
    expect(state.memoryCalls).toBe(1);
  });
}

test('an unrecognized list does not establish optional review',async({page})=>{
  state.listPayload={proposals:null};
  const probe=page.waitForResponse(response=>response.url().endsWith('/memory')&&response.request().method()==='GET');
  await page.goto(base);await probe;
  await expect(page.locator('#memory-refresh')).toBeEnabled();
  await expect(page.locator('#memory')).toBeHidden();
  await expect(page.locator('#memory-notice')).toBeEmpty();
  expect(state.memoryCalls).toBe(1);
});

test('an admitted empty list still enables optional review',async({page})=>{
  state.pending=false;
  await page.goto(base);
  await expect(page.getByRole('heading',{name:'Memory review'})).toBeVisible();
  await expect(page.getByText('No proposals awaiting review.')).toBeVisible();
});

test('review refresh clears stale content and reports a recoverable error after admission',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  await expect(page.getByText('Earlier personal fact')).toBeVisible();
  state.listStatus=403;
  await page.locator('#memory-refresh').click();
  await expect(page.locator('#memory')).toBeVisible();
  await expect(page.locator('#memory-notice')).toHaveAttribute('role','alert');
  await expect(page.locator('#memory-review')).toBeEmpty();
  await expect(page.locator('#memory-list')).toBeEmpty();
  await expect(page.locator('#memory-history')).toBeEmpty();
  state.listStatus=0;
  await page.locator('#memory-refresh').click();
  await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  await expect(page.locator('#memory-notice')).toBeEmpty();
  await expect(page.locator('#memory-notice')).toHaveAttribute('role','status');
});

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

for(const decision of ['approve','reject']) {
  test(`confirmed ${decision} remains visible when refresh fails`,async({page})=>{
    await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();state.failRefresh=true;
    await page.getByRole('button',{name:decision==='approve'?'Approve proposal':'Reject proposal'}).click();
    await expect(page.locator('#memory-notice')).toContainText(decision==='approve'?'Proposal approved.':'Proposal rejected.');
    await expect(page.locator('#memory-notice')).toContainText('review list could not be refreshed');
    expect(state.operations.filter(op=>op.operation==='decide')).toHaveLength(1);
  });
}
for(const [name,text] of [['multibyte','é'.repeat(8192)],['escapable','"'.repeat(16384)]]) {
  test(`accepts ${name} text at the UTF-8 byte limit`,async({page})=>{
    await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
    await page.getByLabel('Text to approve').fill(text);await page.getByRole('button',{name:'Approve proposal'}).click();
    await expect(page.locator('#memory-history')).toContainText('approved');
    expect(state.operations.find(op=>op.operation==='decide').reviewed_text).toBe(text);
  });
}
test('rejects reviewed text over the UTF-8 byte limit before dispatch',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  const input=page.getByLabel('Text to approve');await input.fill('é'.repeat(8193));await page.getByRole('button',{name:'Approve proposal'}).click();
  await expect(input).toHaveJSProperty('validationMessage','Text must be at most 16,384 UTF-8 bytes.');
  expect(state.operations.filter(op=>op.operation==='decide')).toHaveLength(0);
});
test('unprojected raw evidence is absent from DOM and accessibility tree',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  await expect(page.getByText('Earlier personal fact')).toBeVisible();
  expect(await page.locator('html').evaluate(node=>node.outerHTML)).not.toContain('HIDDEN_RAW_EVIDENCE_SENTINEL');
  const cdp=await page.context().newCDPSession(page);const tree=await cdp.send('Accessibility.getFullAXTree');
  expect(JSON.stringify(tree)).not.toContain('HIDDEN_RAW_EVIDENCE_SENTINEL');await cdp.detach();
});
test('another tab signs out and return requires fresh admission',async({page,context})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  await expect(page.getByText('Earlier personal fact')).toBeVisible();
  const other=await context.newPage();await other.goto(base);await other.bringToFront();
  // Headless Chromium keeps all pages visible; drive its visibility event while
  // the real second page changes the shared session.
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));});
  await expect(page.locator('#memory-review')).toBeEmpty();
  await other.getByRole('button',{name:'Sign out of Connect'}).click();
  await page.bringToFront();const readmission=page.waitForResponse(response=>response.url().endsWith('/memory') && response.status()===401);
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));});await readmission;
  await expect(page.locator('#memory')).toBeHidden();
  await expect(page.locator('#memory-list')).toBeEmpty();await expect(page.locator('#memory-history')).toBeEmpty();await expect(page.locator('#memory-review')).toBeEmpty();
  expect(await page.locator('html').evaluate(node=>node.outerHTML)).not.toContain('Earlier personal fact');
  await other.close();
});

for(const decision of ['approve','reject']) {
  test(`confirmed ${decision} is cleared when refresh loses admission`,async({page})=>{
    await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();state.failRefresh=401;
    const expired=page.waitForResponse(response=>response.url().endsWith('/memory')&&response.status()===401);
    await page.getByRole('button',{name:decision==='approve'?'Approve proposal':'Reject proposal'}).click();await expired;
    await expect(page.locator('#memory')).toBeHidden();await expect(page.locator('#memory-notice')).toBeEmpty();
    await expect(page.locator('#notice')).not.toContainText('Proposal approved');await expect(page.locator('#notice')).not.toContainText('Proposal rejected');
    expect(await page.locator('html').evaluate(node=>node.outerHTML)).not.toContain('review list could not be refreshed');
  });
}
test('an unrecognized decision response never displays success',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();state.resultStatus='unknown';
  await page.getByRole('button',{name:'Approve proposal'}).click();await expect(page.locator('#memory-notice')).toContainText('could not be confirmed');
  await expect(page.locator('#memory-notice')).not.toContainText('Proposal approved');
});
test('a delayed private response cannot restore content after the page is hidden',async({page})=>{
  await page.goto(base);await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();state.holdReview=true;
  await page.getByRole('button',{name:'Review proposal-1'}).click();await expect.poll(()=>typeof state.releaseReview).toBe('function');
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));});
  const response=page.waitForResponse(response=>response.url().endsWith('/memory')&&response.request().method()==='POST');state.releaseReview();await response;
  await expect(page.locator('#memory')).toBeHidden();await expect(page.locator('#memory-review')).toBeEmpty();
  expect(await page.locator('html').evaluate(node=>node.outerHTML)).not.toContain('Earlier personal fact');
});
test('history excludes unrecognized decision states',async({page})=>{
  state.history=[{id:'unknown-record',action:'correction',status:'unknown'},{id:'known-record',action:'publish',status:'approved'}];
  await page.goto(base);await expect(page.locator('#memory-history')).toContainText('known-record');
  await expect(page.locator('#memory-history')).not.toContainText('unknown-record');
});

test('signed-out tab stays inert after visibility changes even with a renewed session',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  await page.getByRole('button',{name:'Sign out of Connect'}).click();await expect(page.locator('#memory')).toBeHidden();
  const count=state.memoryCalls;state.lost=false;
  await page.evaluate(()=>{
    Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(150);expect(state.memoryCalls).toBe(count);
  await expect(page.locator('#memory')).toBeHidden();await expect(page.locator('#memory-list')).toBeEmpty();await expect(page.locator('#memory-review')).toBeEmpty();
});
test('initial memory loading waits for the router key request even across visibility changes',async({page})=>{
  state.holdKeys=true;await page.goto(base);await expect.poll(()=>typeof state.releaseKeys).toBe('function');
  await page.evaluate(()=>{
    Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(100);expect(state.memoryCalls).toBe(0);
  state.holdKeys=false;state.releaseKeys();await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  expect(state.keyCalls).toBe(1);expect(state.memoryCalls).toBe(2);
});
test('visibility reload waits for an earlier memory request before dispatch',async({page})=>{
  state.holdList=true;await page.goto(base);await expect.poll(()=>typeof state.releaseList).toBe('function');
  await page.evaluate(()=>{
    Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(100);expect(state.memoryCalls).toBe(1);
  state.holdList=false;state.releaseList();await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  expect(state.memoryCalls).toBe(3);
});
test('prototype names are not interpreted as known proposal actions',async({page})=>{
  state.action='constructor';await page.goto(base);
  await expect(page.locator('#memory-list strong')).toHaveText('Proposal');
});

test('refresh releases its button when a review supersedes the view',async({page})=>{
  await page.goto(base);
  await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  state.holdList=true;
  await page.locator('#memory-refresh').click();
  await expect.poll(()=>typeof state.releaseList).toBe('function');
  await expect(page.locator('#memory-refresh')).toBeDisabled();
  await page.getByRole('button',{name:'Review proposal-1'}).click();
  state.holdList=false;state.releaseList();
  await expect(page.getByLabel('Text to approve')).toBeVisible();
  await expect(page.locator('#memory-refresh')).toBeEnabled();
  await page.getByRole('button',{name:'Close review'}).click();
  await expect(page.locator('#memory-refresh')).toBeEnabled();
  await page.locator('#memory-refresh').click();
  await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  await expect(page.locator('#memory-refresh')).toBeEnabled();
});

test('expired session on sign-out clears private content and blocks reactivation',async({page})=>{
  await page.goto(base);await page.getByRole('button',{name:'Review proposal-1'}).click();
  await expect(page.getByText('Earlier personal fact')).toBeVisible();
  await page.locator('#key-secret').evaluate(node=>{node.value='synthetic-key';});state.logoutStatus=401;
  await page.getByRole('button',{name:'Sign out of Connect'}).click();
  await expect(page.locator('#memory')).toBeHidden();await expect(page.locator('#memory-review')).toBeEmpty();
  await expect(page.locator('#key-secret')).toHaveValue('');await expect(page.locator('#notice')).toContainText('session has expired');
  const count=state.memoryCalls;state.lost=false;
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));});
  await page.waitForTimeout(150);expect(state.memoryCalls).toBe(count);
  expect(await page.locator('html').evaluate(node=>node.outerHTML)).not.toContain('Earlier personal fact');
});

test('an old 401 cannot cancel a fresh visibility re-admission',async({page})=>{
  await page.goto(base);await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  state.holdList=true;state.heldListUnauthorized=true;await page.locator('#memory-refresh').click();
  await expect.poll(()=>typeof state.releaseList).toBe('function');
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));});
  const response=page.waitForResponse(response=>response.url().endsWith('/memory')&&response.status()===401);
  state.holdList=false;state.releaseList();await response;
  await expect(page.getByRole('button',{name:'Review proposal-1'})).toBeVisible();
  await expect(page.locator('#memory-refresh')).toBeEnabled();
});

for(const history of [null, {}, [null]]) {
  test(`malformed history ${JSON.stringify(history)} gives a safe error`,async({page})=>{
    state.history=history;const errors=[];page.on('pageerror',error=>errors.push(error.message));
    await page.goto(base);await expect(page.locator('#memory-notice')).toContainText('Memory review is unavailable. Refresh and try again.');
    await expect(page.locator('#memory-list')).toBeEmpty();await expect(page.locator('#memory-history')).toBeEmpty();
    expect(errors).toEqual([]);
  });
}


test('Home shows bounded publication status only for approved publication',async({page})=>{
  state.pending=false;
  state.history=[
    {id:'published',action:'publish',status:'approved',publication_status:'applied',job_receipt:'PRIVATE_RECEIPT'},
    {id:'held',action:'publish',status:'approved',publication_status:'held_for_recovery'},
    {id:'unknown',action:'publish',status:'approved',publication_status:'unknown'},
    {id:'correction',action:'correction',status:'approved',publication_status:'applied'},
    {id:'rejected',action:'publish',status:'rejected',publication_status:'applied'},
    {id:'malformed',action:'publish',status:'approved',publication_status:'PRIVATE_NATIVE_VALUE'},
  ];
  await page.goto(base);
  const history=page.locator('#memory-history');
  await expect(history).toContainText('approved · Published · published');
  await expect(history).toContainText('approved · Publication held for recovery · held');
  await expect(history).toContainText('approved · Publication outcome unknown · unknown');
  await expect(history).toContainText('approved · correction');
  await expect(history).toContainText('rejected · rejected');
  await expect(history).toContainText('approved · malformed');
  await expect(history).not.toContainText('PRIVATE_');
});


test('checking an unknown publication sends only its proposal and refreshes history',async({page})=>{
  state.pending=false;
  state.history=[{id:'publication-1',action:'publish',status:'approved',publication_status:'unknown'}];
  await page.goto(base);
  const check=page.getByRole('button',{name:'Check publication publication-1'});
  await expect(check).toBeVisible();
  expect(state.operations.every(operation=>operation.operation==='history')).toBe(true);
  await check.click();
  await expect(page.locator('#memory-history')).toContainText('approved · Published · publication-1');
  await expect(check).toHaveCount(0);
  expect(state.operations.filter(operation=>operation.operation!=='history')).toEqual([
    {operation:'reconcile_publication',proposal_id:'publication-1'}
  ]);
});

test('opening review during a publication check preserves the panel and updates the result',async({page})=>{
  state.history=[{id:'publication-1',action:'publish',status:'approved',publication_status:'unknown'}];
  state.holdPublication=true;
  await page.goto(base);
  const check=page.getByRole('button',{name:'Check publication publication-1'});
  await check.click();
  await expect.poll(()=>Boolean(state.releasePublication)).toBe(true);
  await page.getByRole('button',{name:'Review proposal-1'}).click();
  state.releasePublication();
  await expect(page.getByRole('button',{name:'Approve proposal'})).toBeVisible();
  await expect(page.locator('#memory-history')).toContainText('approved · Published · publication-1');
  await expect(check).toHaveCount(0);
});

test('publication check reports a failed list refresh separately',async({page})=>{
  state.history=[{id:'publication-1',action:'publish',status:'approved',publication_status:'unknown'}];
  await page.goto(base);
  const check=page.getByRole('button',{name:'Check publication publication-1'});
  await expect(check).toBeVisible();
  state.listStatus=503;
  await check.click();
  await expect(page.locator('#memory-notice')).toContainText('Publication confirmed. The review list could not be refreshed.');
  await expect(page.locator('#memory-refresh')).toBeEnabled();
});
