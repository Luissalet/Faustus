const BLOQUES = [{ value: 'Ropa', label: 'Clothes' }, { value: 'Aseo', label: 'Toiletries' }, { value: 'Aparatos', label: 'Devices' }, { value: 'Papeles', label: 'Papers' }];
const CUANTO = [{ value: 'una', label: 'One' }, { value: 'dia', label: 'One a day' }, { value: 'dos', label: 'One every two days' }, { value: 'tres', label: 'One every three days' }];
const CADA = { dia: 1, dos: 2, tres: 3 };
const SIEMPRE = [
  ['T-shirts', 'Ropa', 'dia'], ['Socks', 'Ropa', 'dia'], ['Underwear', 'Ropa', 'dia'], ['Trousers', 'Ropa', 'tres'], ['Pyjamas', 'Ropa', 'una'], ['Coat', 'Ropa', 'una'],
  ['Toothbrush', 'Aseo', 'una'], ['Deodorant', 'Aseo', 'una'], ['Medicines', 'Aseo', 'una'],
  ['Phone charger', 'Aparatos', 'una'], ['Headphones', 'Aparatos', 'una'],
  ['ID card', 'Papeles', 'una'], ['Bank cards', 'Papeles', 'una'], ['Tickets', 'Papeles', 'una'],
].map(([nombre, bloque, cuanto], pos) => ({ nombre, bloque, cuanto, pos }));

function Maleta() {
  const cosas = useList('cosas', { order: 'manual', seed: SIEMPRE });
  const [viaje, setViaje] = useValue('viaje', { nombre: '', dias: 3 });
  const dentro = cosas.filter(c => c.dentro);
  const cantidad = c => CADA[c.cuanto] ? Math.max(1, Math.ceil(viaje.dias / CADA[c.cuanto])) : 1;
  const campos = [
    { name: 'nombre', label: 'What', required: true, placeholder: 'Swimsuit' },
    { name: 'bloque', label: 'Block', type: 'choice', options: BLOQUES, default: BLOQUES[0].value, required: true },
    { name: 'cuanto', label: 'How many', type: 'choice', options: CUANTO, default: 'una', required: true }];
  const editar = async c => { const r = await askFor(c.nombre, campos, { value: c }); if (r) cosas.update(c, r); };
  const otro = async () => {
    const r = await askFor('Another trip', [{ name: 'nombre', label: 'Where', placeholder: 'Lisbon' }, { name: 'dias', label: 'Days', type: 'number', min: 1, required: true, default: 3 }], { yes: 'Start' });
    if (r) { dentro.forEach(c => cosas.update(c, { dentro: false })); setViaje({ nombre: r.nombre || '', dias: r.dias }); }
  };

  return html`
    <App title=${viaje.nombre || 'Suitcase'} summary=${cosas.length && dentro.length === cosas.length ? 'All packed' : `${cosas.length - dentro.length} of ${cosas.length} left`}
      actions=${html`<Button small icon="plane" onClick=${otro}>Another trip</Button>`}>
      <Meter label="Packed" value=${dentro.length} max=${cosas.length || 1} active />
      <Row><Stepper label="Days" min=${1} max=${90} value=${viaje.dias} onChange=${dias => setViaje(v => ({ ...v, dias }))} /></Row>
      ${BLOQUES.map(b => {
        const suyas = cosas.filter(c => c.bloque === b.value);
        const faltan = suyas.filter(c => !c.dentro).length;
        return suyas.length > 0 && html`
          <Section key=${b.value} title=${b.label} detail=${faltan ? `${faltan} left` : 'done'} fold>
            <List of=${suyas} item=${c => html`<Item title=${c.nombre} done=${c.dentro} onCheck=${v => cosas.update(c, { dentro: v })} after=${cantidad(c) > 1 ? cantidad(c) : ''} onEdit=${() => editar(c)} onRemove=${() => cosas.remove(c)} />`} />
          </Section>`;
      })}
      <Section title="Add"><Form fields=${campos} save="Add" onSave=${c => cosas.add(c)} /></Section>
    </App>`;
}
run(Maleta);
