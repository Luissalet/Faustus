function Fechas() {
  const fechas = useList('fechas', { order: 'dia' });
  useTick(60000);
  const con = fechas.map(f => { let dia = f.dia; if (f.anual) { const hoy = today(); dia = `${hoy.slice(0, 4)}${f.dia.slice(4)}`; if (dia < hoy) dia = `${Number(hoy.slice(0, 4)) + 1}${f.dia.slice(4)}`; } return { ...f, dia, quedan: daysBetween(today(), dia) }; });
  const vienen = sortBy(con.filter(f => f.quedan >= 0), 'quedan');
  const pasadas = sortBy(con.filter(f => f.quedan < 0), 'dia', true);
  const proxima = vienen[0];
  const falta = f => f.quedan === 0 ? 'Hoy' : f.quedan === 1 ? 'Mañana' : plural(f.quedan, 'día', 'días');
  const campos = [{ name: 'nombre', label: 'Qué', required: true, placeholder: 'Vacaciones' }, { name: 'dia', label: 'Día', type: 'date', required: true }, { name: 'anual', label: 'Cada año', type: 'check' }];
  const editar = async f => { const r = await askFor(f.nombre, campos, { value: fechas.get(f.id) }); if (r) fechas.update(f.id, r); };
  return html`
    <App title="Cuenta atrás" summary=${proxima ? `${proxima.nombre}: ${falta(proxima).toLowerCase()}` : 'Sin fechas'}>
      ${proxima ? html`<Big value=${proxima.quedan === 0 ? 'Hoy' : proxima.quedan} unit=${proxima.quedan > 0 ? (proxima.quedan === 1 ? 'día' : 'días') : ''} label=${proxima.nombre} detail=${day(proxima.dia, 'long')} />` : html`<Empty title="Pon la primera fecha" />`}
      ${vienen.length > 1 && html`<Section title="Después"><List of=${vienen.slice(1)} item=${f => html`<Item title=${f.nombre} detail=${day(f.dia, 'long')} after=${falta(f)} onEdit=${() => editar(f)} onRemove=${() => fechas.remove(f.id)} />`} /></Section>`}
      <Section title="Añadir una fecha"><Form fields=${campos} save="Añadir" onSave=${o => { const f = fechas.add(o); if (f.dia > today()) remind('fecha-' + f.id, { at: `${addDays(f.dia, -1)}T10:00:00`, text: `Mañana: ${f.nombre}` }); }} /></Section>
      ${pasadas.length > 0 && html`<Section title="Pasadas" count=${pasadas.length} fold="closed"><List of=${pasadas} item=${f => html`<Item title=${f.nombre} detail=${`${day(f.dia)}, ${ago(f.dia)}`} onRemove=${() => fechas.remove(f.id)} />`} /></Section>`}
    </App>`;
}
run(Fechas);
