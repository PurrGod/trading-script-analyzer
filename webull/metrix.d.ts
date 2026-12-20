declare module 'metrix' {
  export class EMA { constructor(p: number); step(v: number): number; }
  export class SMA { constructor(p: number); step(v: number): number; }
  export class RSI { constructor(p: number); step(v: number): number; }
  export interface CustomIndicatorOptions { [k: string]: any; }
  export class CustomIndicator {
    constructor(o: CustomIndicatorOptions);
    bar: Bar;
    defineIndicator(a: string, b: string, c: boolean): void;
    defineInput(name: string, def: any, opts?: any): any;
    definePlot(name: string, opts?: any): PlotHandle;
  }
  export interface Bar { open: number; high: number; low: number; close: number; volume: number; }
  export type PlotHandle = (v: number) => void;
  export enum PlotType { Line, Cross }
  export const Color: any;
}
