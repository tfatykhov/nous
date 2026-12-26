import { mount } from 'svelte';
import './app.css';
import App from './App.svelte';

import Owner from './views/Owner.svelte';

const target = document.getElementById('app')!;
const stage = target.dataset.owner;
export default stage && stage !== 'ready' ? mount(Owner, {target, props: {stage}}) : mount(App, {target});
