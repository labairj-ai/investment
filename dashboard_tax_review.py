"""Review UI embedded in the portfolio dashboard."""
REVIEW_PANEL = """
<style>
#ccReview {width:min(650px,90vw);max-height:86vh;padding:0;border:0;border-radius:16px;color:#172440;background:white;box-shadow:0 20px 70px #142b4740}
#ccReview::backdrop {background:#0e1f3b88}
#ccReview section {padding:18px 20px;font-size:14px;line-height:1.5}
#ccReview header,#ccReview .rvRow {display:flex;justify-content:space-between;align-items:center;gap:12px;padding:14px 20px;border-bottom:1px solid #e4e9f1}
#ccReview header {background:#172440;color:white;font-size:17px}
#ccReview .rvRow {padding:12px 0}
#ccReview small {display:block;font-size:12px;color:#52637b}
#ccReview button,.reviewLink {cursor:pointer;border:1px solid #cdd9e9;background:#f5f8fc;border-radius:8px;padding:8px 12px;color:#194778;font-weight:600}
#ccReview button.primary {background:#155383;color:white;border-color:#155383}
#ccReview button:disabled {opacity:.45;cursor:default}
#ccReview label {display:block;font-size:13px;font-weight:600;margin:12px 0}
#ccReview input,#ccReview select {display:block;box-sizing:border-box;padding:10px;border-radius:7px;width:100%;font-size:16px;border:1px solid #bac7db;background:white;color:#172440;margin-top:4px}
#ccReview .rvPreview {background:#eef5fc;padding:12px;border-radius:9px;margin:16px 0}
#ccReview p {margin:10px 0}
</style>
<dialog id="ccReview" aria-labelledby="rvTitle">
<header><strong id="rvTitle">Covered call reviews</strong><button type="button" onclick="this.closest('dialog').close()">Close</button></header>
<section id="rvBody"></section>
</dialog>
"""

REVIEW_JS = r"""
function openLossReviews(id=null, saved=false, message='') {
  const modal=document.getElementById('ccReview'), box=document.getElementById('rvBody');
  if (!modal.open) modal.showModal();
  modal.scrollTop=0;
  const all=_allCCPositions.filter(p=>p.review_key || p.tax_review);
  const pending=all.filter(p=>p.tax_review), done=all.filter(p=>p.review_source);
  const money=n=>'$'+n.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
  const title=p=>p.ticker+' · '+money(p.strike)+' call · '+p.closed_date;
  const p=all.find(x=>x.id===id);
  const button=(text,action,primary=false)=>{
    const b=document.createElement('button'); b.type='button'; b.textContent=text;
    b.onclick=action; if(primary)b.className='primary'; return b;
  };
  box.replaceChildren();
  if(!p) {
    box.append(button('Pending ('+pending.length+')',()=>openLossReviews(),!saved),' ',
               button('Reviewed ('+done.length+')',()=>openLossReviews(null,true),saved));
    const intro=document.createElement('p');
    intro.textContent=message || 'All years · Review each trade against your records. Unresolved losses remain provisional.';
    intro.setAttribute('role','status');box.append(intro);
    const rows=(saved?done:pending).slice().sort((a,b)=>a.net_premium-b.net_premium);
    if(!rows.length)box.append(saved?'No saved reviews.':'No pending reviews.');
    for(const item of rows){
      const row=document.createElement('div');row.className='rvRow';
      const label=document.createElement('div'),sub=document.createElement('small');
      label.textContent=title(item);
      sub.textContent=(item.net_premium<0?money(-item.net_premium)+' loss':'Assignment')+' · '+(item.review_source||'Needs review');
      label.append(sub);
      row.append(label,button(saved?'View':'Review',()=>openLossReviews(item.id,saved),!saved));box.append(row);
    }
    return;
  }
  box.append(button('‹ All reviews',()=>openLossReviews(null,!!p.review_source)));
  const heading=document.createElement('h3');heading.textContent=title(p);box.append(heading);
  if(!p.review_key){
    box.append('Assignment review requires matching the stock sale and checking its FIFO lots. Correct the underlying sale record before refreshing.');
    return;
  }
  const loss=Math.round(-p.net_premium*100);
  const days=Math.round((Date.parse(p.expiry)-Date.parse(p.opened_date))/86400000);
  const detail=document.createElement('p');
  detail.textContent=money(loss/100)+' loss · Opened '+p.opened_date+' · Expiry '+p.expiry+' ('+days+' days)';
  box.append(detail);
  const why=document.createElement('p');
  why.textContent=days<=30?'The call was written 30 days or less before expiry. Check offsetting positions and year-end gains before deciding whether any loss is deferred.':
    'Verify the grant-day stock price and listed strikes, the holding periods of the covered shares and any offsetting gains at year-end.';
  box.append(why);
  const link=document.createElement('a');link.href='https://www.irs.gov/publications/p550';
  link.target='_blank';link.rel='noopener noreferrer';link.textContent='IRS Publication 550 · Options and straddles';box.append(link);
  const form=document.createElement('div');box.append(form);
  const error=document.createElement('p');error.setAttribute('role','alert');error.style.color='#9b2929';box.append(error);
  async function submit(action,values,control){
    control.disabled=true;error.textContent='Saving…';
    try{
      const response=await fetch('/api/cc-tax-review',{method:'POST',
        headers:{'Content-Type':'application/json','X-CC-Tax-Review':'1'},
        body:JSON.stringify({id:p.id,key:p.review_key,revision:p.review_revision,action,...values})});
      const data=await response.json();
      if(!response.ok||!data.ok)throw Error(data.error||'Unable to save.');
      await loadCCPositions();
      const updated=_allCCPositions.find(x=>x.id===p.id);
      if(!updated||updated.review_revision===p.review_revision)throw Error('Review recorded. Refresh to load the new totals.');
      if(modal.open && box.contains(control))openLossReviews(null,false,action==='save'?'Review saved. Tax estimate updated.':'Reopened for review.');
    }catch(e){error.textContent=e.message;control.disabled=false;}
  }
  if(p.review_source){
    const info=document.createElement('p');
    info.textContent=p.review_source+' · Short-term '+money(-p.tax_st)+' · Long-term '+money(-p.tax_lt)+' · Deferred '+money(p.tax_deferred);
    form.append(info,button('Reopen review',e=>{
      if(confirm('Reopen this loss and restore its provisional treatment?'))submit('reopen',{},e.currentTarget);
    }));
    return;
  }
  form.innerHTML=`
    <label>Verified loss treatment<select id="rvMode"><option value="">Choose treatment</option>
    <option value="st">All short-term</option><option value="lt">All long-term</option>
    <option value="deferred">Defer entire loss</option><option value="split">Split amounts</option></select></label>
    <div id="rvSplit" hidden><small>Enter positive loss amounts in dollars. Use 0 where applicable.</small>
    <label>Short-term<input id="rvST" inputmode="decimal"></label>
    <label>Long-term<input id="rvLT" inputmode="decimal"></label>
    <label>Deferred<input id="rvDeferred" inputmode="decimal"></label></div>
    <label>Supporting record<select id="rvSource"><option value="">Select source</option>
    <option>Broker statement</option><option>Tax professional</option><option>Verified records</option></select></label>
    <div class="rvPreview" aria-live="polite"></div>`;
  const save=button('Confirm and save',()=>{},true);form.append(save);
  const field=k=>form.querySelector('#rv'+k);
  function preview(){
    const mode=field('Mode').value, source=field('Source').value;
    field('Split').hidden=mode!=='split';
    const amounts=['ST','LT','Deferred'].map(k=>{
      if(mode!=='split')return k.toLowerCase()===mode?loss:0;
      const s=field(k).value.trim();
      return /^\d+(\.\d{1,2})?$/.test(s)?Math.round(Number(s)*100):NaN;
    });
    const [st,lt,deferred]=amounts;
    const valid=mode && st+lt+deferred===loss;
    const previewBox=form.querySelector('.rvPreview');
    previewBox.textContent=valid?'Short-term '+money(st/100)+' · Long-term '+money(lt/100)+' · Deferred '+money(deferred/100):
      mode?'Amounts must total '+money(loss/100)+'.':'Choose a treatment only after checking your records.';
    if(valid && typeof _currentYearTax!=='undefined' && _currentYearTax && p.closed_date.startsWith(String(Math.max(2026,new Date().getFullYear()-1)))){
      const t=_currentYearTax;
      const a=Math.max(0,t.stGain-p.tax_st-st/100), b=Math.max(0,t.ltGain-p.tax_lt-lt/100);
      const rate=k=>Number(document.getElementById(k).value)/100;
      const niit=document.getElementById('tax-niit').checked?.038*Math.min(a+b,Math.max(0,(CURRENT_BRACKET.magi||0)-250000)):0;
      const next=a*rate('tax-st-rate')+b*rate('tax-lt-rate')+niit;
      previewBox.append(document.createElement('br'),'Estimated tax '+money(t.totTax)+' → '+money(next));
    }
    save.disabled=!valid||!source;
    save.onclick=()=>submit('save',{st,lt,deferred,source},save);
  }
  form.oninput=preview;preview();
}
"""
