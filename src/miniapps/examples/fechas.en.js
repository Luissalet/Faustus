function Fechas() {
  const fechas = useList('fechas', { order: 'dia' });
  useTick(60000);
  const con = fechas.map(f => { let dia = f.dia; if (f.anual) { const hoy = today(); dia = `${hoy.slice(0, 4)}${f.dia.slice(4)}`; if (dia < hoy) dia = `${Number(hoy.slice(0, 4)) + 1}${f.dia.slice(4)}`; } return { ...f, dia, quedan: daysBetween(today(), dia) }; });
  const vienen = sortBy(con.filter(f => f.quedan >= 0), 'quedan');
  const pasadas = sortBy(con.filter(f => f.quedan < 0), 'dia', true);
  const proxima = vienen[0];
  const falta = f => f.quedan === 0 ? 'Today' : f.quedan === 1 ? 'Tomorrow' : plural(f.quedan, 'day', 'days');
  const campos = [{ name: 'nombre', label: 'What', required: true, placeholder: 'Holidays' }, { name: 'dia', label: 'Day', type: 'date', required: true }, { name: 'anual', label: 'Every year', type: 'check' }];
  const editar = async f => { const r = await askFor(f.nombre, campos, { value: fechas.get(f.id) }); if (r) fechas.update(f.id, r); };
  return html`
    <App title="Countdown" summary=${proxima ? `${proxima.nombre}: ${falta(proxima).toLowerCase()}` : 'No dates'}>
      ${proxima ? html`<Big value=${proxima.quedan === 0 ? 'Today' : proxima.quedan} unit=${proxima.quedan > 0 ? (proxima.quedan === 1 ? 'day' : 'days') : ''} label=${proxima.nombre} detail=${day(proxima.dia, 'long')} />` : html`<Empty title="Add the first date" />`}
      ${vienen.length > 1 && html`<Section title="After that"><List of=${vienen.slice(1)} item=${f => html`<Item title=${f.nombre} detail=${day(f.dia, 'long')} after=${falta(f)} onEdit=${() => editar(f)} onRemove=${() => fechas.remove(f.id)} />`} /></Section>`}
      <Section title="Add a date"><Form fields=${campos} save="Add" onSave=${o => { const f = fechas.add(o); if (f.dia > today()) remind('fecha-' + f.id, { at: `${addDays(f.dia, -1)}T10:00:00`, text: `Tomorrow: ${f.nombre}` }); }} /></Section>
      ${pasadas.length > 0 && html`<Section title="Past" count=${pasadas.length} fold="closed"><List of=${pasadas} item=${f => html`<Item title=${f.nombre} detail=${`${day(f.dia)}, ${ago(f.dia)}`} onRemove=${() => fechas.remove(f.id)} />`} /></Section>`}
    </App>`;
}
run(Fechas);
