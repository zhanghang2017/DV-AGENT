export interface Tool { type: 'function'; function: { name: string; description: string; parameters: Record<string,unknown> } }
export const tool = (name: string, description: string, properties: Record<string, unknown> = {}, required: string[] = []): Tool => ({type:'function', function:{name,description,parameters:{type:'object',properties,required,additionalProperties:false}}});
export const str = {type:'string'};
export const num = {type:'number'};
