/** 调用本插件接口；统一把 { error } 和网络错误变成异常。 */
function useApi(props) {
  const base = () => `plugin/${props.pluginId || 'MalSync'}`;
  const check = data => {
    if (data?.error) throw new Error(data.error)
    return data
  };
  return {
    get: async path => check(await props.api.get(`${base()}/${path}`)),
    post: async (path, body = {}) => check(await props.api.post(`${base()}/${path}`, body)),
  }
}

const messageOf = error => error?.message || '请求失败，请稍后再试';

export { messageOf as m, useApi as u };
