#include <cstdio>
#include <cstdlib>

struct TreeNode {
    int value;
    struct TreeNode *left;
    struct TreeNode *right;
};

TreeNode *create_node(int value)
{
    TreeNode *node = (TreeNode *)malloc(sizeof(TreeNode));
    if (node == nullptr)
    {
        return nullptr;
    }
    node->value = value;
    node->left = nullptr;
    node->right = nullptr;
    return node;
}

TreeNode *insert_node(TreeNode *root, int value)
{
    if (root == nullptr)
    {
        return create_node(value);
    }
    if (value < root->value)
    {
        root->left = insert_node(root->left, value);
    }
    else if (value > root->value)
    {
        root->right = insert_node(root->right, value);
    }
    return root;
}

int contains_value(TreeNode *root, int target)
{
    if (root == nullptr)
    {
        return 0;
    }
    if (root->value == target)
    {
        return 1;
    }
    if (target < root->value)
    {
        return contains_value(root->left, target);
    }
    return contains_value(root->right, target);
}

void inorder_print(TreeNode *root)
{
    if (root == nullptr)
    {
        return;
    }
    inorder_print(root->left);
    printf("%d ", root->value);
    inorder_print(root->right);
}

void free_tree(TreeNode *root)
{
    if (root == nullptr)
    {
        return;
    }
    free_tree(root->left);
    free_tree(root->right);
    free(root);
}

int main(void)
{
    int values[] = {8, 3, 10, 1, 6, 14, 4, 7, 13};
    int count = (int)(sizeof(values) / sizeof(values[0]));
    TreeNode *root = nullptr;
    int i;

    for (i = 0; i < count; ++i)
    {
        root = insert_node(root, values[i]);
        if (root == nullptr)
        {
            printf("memory allocation failed\n");
            return 1;
        }
    }

    printf("Inorder traversal: ");
    inorder_print(root);
    printf("\n");

    printf("Contains 7? %s\n", contains_value(root, 7) ? "yes" : "no");
    printf("Contains 2? %s\n", contains_value(root, 2) ? "yes" : "no");

    free_tree(root);
    return 0;
}
