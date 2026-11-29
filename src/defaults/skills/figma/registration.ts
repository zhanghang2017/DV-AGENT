import type {BuiltinSkillPackage} from '../../../desktop/builtin-packages.js';
import {exportPng} from './scripts/export.js';

export const figmaPackage:BuiltinSkillPackage={
  id:'builtin-figma',
  folder:'figma',
  skill:{name:'Figma 读稿',command:'/figma',tools:['figma_read_layout','figma_read_frame','figma_list_frames']},
  service:{
    name:'Figma',
    provider:'figma',
    entry:'scripts/server.mjs',
    description:'读取画板布局和样式，或将选中的画板或图层下载为 PNG。测试连接检查本地服务，使用工具时验证令牌与文件权限。',
    credential:{
      key:'FIGMA_ACCESS_TOKEN',
      label:'Figma 个人访问令牌',
      hint:'在 Figma 的安全设置中创建令牌，并勾选 file_content:read。令牌加密保存在这台电脑上。',
      normalize(value){
        if(typeof value!=='string'||value.length>1024||/[^\x21-\x7e]/.test(value.trim()))throw new Error('请输入有效的 Figma 个人访问令牌');
        return value.trim();
      },
    },
    effects:{figma_download_image:exportPng},
  },
};
