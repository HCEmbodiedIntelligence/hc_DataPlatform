import { definePage } from "../../shared/routing/page-descriptor";

export const page = definePage({
  id: "P31",
  enabled: true,
  routes: [
    {
      path: "/data-trim",
      requiredCapabilities: ["dataset.read", "annotation_task.read"],
      navigation: {
        label: "数据裁剪",
        groupId: "production",
        order: 10,
        visibility: "discoverable",
      },
      lazy: () => import("./page"),
    },
  ],
});
export default page.routes;
